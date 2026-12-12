#!/usr/bin/env python3
"""
hls_download.py - download an HLS (.m3u8) stream, or a direct video file (.mp4 ...),
the way a download manager does.

Usage:
  python hls_download.py URL -o video.mp4 [--referer URL] [--cookie "a=b; c=d"]
                         [--user-agent UA] [--header "Name: value" ...] [--quality best|worst|720]
                         [--threads 8] [--limit 20] [--retries 6]

  --threads N   connections used at the same time for this video (default 8)
  --limit X     speed limit in megabits per second (Mbps); 0 = no limit
  --control F   JSON file checked every second; {"limit_mbps": 10} changes the
                limit while downloading (used by the app)
  --events      print machine-readable progress lines (used by the app)
  --no-subs     don't save subtitles (saved by default when the stream has them)
  --sub-langs   only these subtitle languages, e.g. en,tr
  --sub-format  srt (default) or vtt
  --sub URL     an extra subtitle file to save next to the video (repeatable)
  --direct      the link is a video file (.mp4, .webm ...) rather than a playlist; it's
                then split into pieces downloaded over several connections (byte ranges)

Needs only the Python standard library. AES-128 encrypted streams additionally
need:  pip install cryptography
If ffmpeg is installed and the output ends in .mp4, the result is remuxed to MP4.

Reliability:
  * every request is retried with growing pauses; 429 / 5xx / timeouts are retried
    longer, 404 / 410 give up quickly
  * pieces that still fail get a second, slower pass before giving up
  * an interrupted download resumes where it stopped (pieces are kept in
    <output>.parts until the file is complete)
  * an error page served instead of video is detected and retried

Subtitles listed in the playlist are saved next to the video as
<name>.<language>.srt; a subtitle that fails never fails the video.

Exit codes: 0 ok | 2 playlist unreadable / link expired | 3 some pieces failed
            4 DRM / unsupported | 5 disk / output problem | 130 cancelled

Also usable as a library: download(url, output, headers, ...) with a shared
Bandwidth object (limit + speed meter) - bulk_grab.py uses it that way.
"""
import argparse
import collections
import concurrent.futures as cf
import json
import os
import random
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from urllib.parse import urljoin

DEFAULT_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/131.0 Safari/537.36")
CHUNK = 64 * 1024


# ------------------------------------------------------------------ errors
class DLError(Exception):
    code = 1


class PlaylistError(DLError):
    code = 2


class SegmentsError(DLError):
    code = 3


class UnsupportedError(DLError):
    code = 4


class OutputError(DLError):
    code = 5


class Cancelled(DLError):
    code = 130


class FetchError(Exception):
    def __init__(self, msg, status=None, permanent=False):
        super().__init__(msg)
        self.status, self.permanent = status, permanent


# ------------------------------------------------------------------ bandwidth
class Bandwidth:
    """Shared speed limit (token bucket) + speed meter for any number of threads.

    limit is in bytes per second; 0 means unlimited. It can be changed at any time.
    """

    def __init__(self, limit_bps=0):
        self.limit = float(limit_bps or 0)
        self.total = 0
        self._lock = threading.Lock()
        self._tokens = 0.0
        self._last = time.monotonic()
        self._samples = collections.deque()

    @staticmethod
    def mbps_to_bytes(mbps):
        return max(0.0, float(mbps or 0)) * 1_000_000 / 8

    def set_limit_mbps(self, mbps):
        with self._lock:
            self.limit = self.mbps_to_bytes(mbps)
            self._tokens = min(self._tokens, 0.0)

    def consume(self, n):
        now = time.monotonic()
        with self._lock:
            self.total += n
            self._samples.append((now, n))
            while self._samples and self._samples[0][0] < now - 3:
                self._samples.popleft()
            lim = self.limit
            if lim <= 0:
                self._tokens, self._last = 0.0, now
                return
            burst = max(lim * 0.2, CHUNK)
            self._tokens = min(burst, self._tokens + (now - self._last) * lim)
            self._last = now
            self._tokens -= n
            wait = -self._tokens / lim if self._tokens < 0 else 0.0
        if wait > 0:
            time.sleep(min(wait, 10))

    def rate(self, window=2.0):
        """Current speed in bytes per second (average over the last `window` seconds)."""
        now = time.monotonic()
        with self._lock:
            got = sum(n for t, n in self._samples if t >= now - window)
        return got / window


def fmt_rate(bps):
    mbit = bps * 8 / 1_000_000
    return f"{mbit:.1f} Mbps" if mbit >= 1 else f"{bps * 8 / 1000:.0f} kbps"


# ------------------------------------------------------------------ http
def make_headers(referer=None, cookie=None, user_agent=None, extra=None):
    h = {"User-Agent": user_agent or DEFAULT_UA, "Accept": "*/*"}
    for k, v in (extra or {}).items():  # other headers the browser sent (accept, sec-fetch-*, ...)
        h["-".join(w.capitalize() for w in k.split("-"))] = v
    if referer:
        h["Referer"] = referer
        parts = referer.split("/")
        if len(parts) >= 3:
            h["Origin"] = "/".join(parts[:3])
    if cookie:
        h["Cookie"] = cookie
    return h


MAIN_HEADERS = ("referer", "cookie", "user-agent")


def browser_headers(h):
    """Download headers from what the browser sent for a stream (as stream_grab.measure keeps it)."""
    return make_headers(h.get("referer"), h.get("cookie"), h.get("user-agent"),
                        {k: v for k, v in h.items() if k not in MAIN_HEADERS})


def header_flags(h):
    """CLI flags that give hls_download.py the same headers."""
    flags = []
    for k, flag in (("referer", "--referer"), ("user-agent", "--user-agent"), ("cookie", "--cookie")):
        if h.get(k):
            flags += [flag, h[k]]
    for k, v in h.items():
        if k not in MAIN_HEADERS:
            flags += ["--header", f"{k}: {v}"]
    return flags


def parse_header_args(items):
    extra = {}
    for item in items or []:
        k, sep, v = item.partition(":")
        if not sep or not k.strip():
            raise SystemExit(f'--header needs "Name: value", got {item!r}')
        extra[k.strip().lower()] = v.strip()
    return extra


def _describe(e):
    if isinstance(e, urllib.error.HTTPError):
        return f"HTTP {e.code}"
    if isinstance(e, urllib.error.URLError):
        return f"network error ({e.reason})"
    if isinstance(e, TimeoutError) or "timed out" in str(e):
        return "timed out"
    return f"{e.__class__.__name__}: {e}"


def _pause(seconds, cancel):
    end = time.time() + seconds
    while time.time() < end:
        if cancel is not None and cancel.is_set():
            raise Cancelled("cancelled")
        time.sleep(0.2)


def fetch(url, headers, retries=6, media=False, timeout=30, bw=None, cancel=None, rng=None):
    """GET with retries, read in chunks (so speed limit + meter work smoothly).
    media=True rejects HTML error pages served instead of video (by their content, not the label).
    rng=(first, last): fetch exactly those bytes. Servers may answer a range with less than was
    asked (some cap every answer at e.g. 2 MB, as browsers expect): the rest is asked for next."""
    if rng is None:
        return _fetch_one(url, headers, retries, media, timeout, bw, cancel, None)
    first, end = rng
    parts = []
    while first <= end:
        data = _fetch_one(url, headers, retries, media, timeout, bw, cancel, (first, end))
        parts.append(data)
        first += len(data)
    return b"".join(parts)


def _fetch_one(url, headers, retries, media, timeout, bw, cancel, rng):
    """One GET (with retries). With rng, returns the first 1..n bytes of the range the server sent."""
    last, status = None, None
    for attempt in range(retries):
        if cancel is not None and cancel.is_set():
            raise Cancelled("cancelled")
        try:
            h = headers if rng is None else dict(headers, Range=f"bytes={rng[0]}-{rng[1]}")
            req = urllib.request.Request(url, headers=h)
            with urllib.request.urlopen(req, timeout=timeout) as r:
                want = None if rng is None else rng[1] - rng[0] + 1
                parts, got = [], 0
                if rng is not None:
                    if r.status != 206:
                        head = r.read(64)
                        if head.lstrip().lower().startswith((b"<!doctype", b"<html", b"<head", b"<body")):
                            raise FetchError("got a web page instead of video (blocked or expired)")
                        raise FetchError("the server ignored the byte range", r.status, permanent=True)
                    m = re.match(r"bytes\s+(\d+)-", r.headers.get("Content-Range") or "")
                    if m and int(m.group(1)) != rng[0]:
                        raise FetchError(f"the server sent bytes from {m.group(1)} instead of {rng[0]}")
                expected = r.headers.get("Content-Length")
                while True:
                    if cancel is not None and cancel.is_set():
                        raise Cancelled("cancelled")
                    # some servers ignore the end of the range and send the rest of the file:
                    # stop once the piece is complete
                    c = r.read(CHUNK if want is None else min(CHUNK, want - got))
                    if not c:
                        break
                    parts.append(c)
                    got += len(c)
                    if bw is not None:
                        bw.consume(len(c))
                    if want is not None and got >= want:
                        break
                data = b"".join(parts)
            if want is not None:
                expected = None  # checked against the piece size below
            # judged by the bytes: some servers label real video as text/html
            if media and data[:64].lstrip().lower().startswith((b"<!doctype", b"<html", b"<head", b"<body")):
                raise FetchError("got a web page instead of video (blocked or expired)")
            if not data:
                raise FetchError("empty response")
            return data
        except Cancelled:
            raise
        except urllib.error.HTTPError as e:
            last, status = _describe(e), e.code
            if e.code in (400, 404, 410) and attempt >= 1:
                raise FetchError(last, status, permanent=True)
            if e.code in (401, 403) and attempt >= 2:
                raise FetchError(last + " (link expired or access refused)", status, permanent=True)
            wait = 2 ** attempt
            if e.code == 429:
                ra = e.headers.get("Retry-After", "")
                wait = int(ra) if ra.isdigit() else max(wait, 5)
        except FetchError as e:
            if e.permanent:
                raise
            last, status = str(e), e.status
            wait = 2 ** attempt
        except Exception as e:  # timeouts, resets, DNS hiccups
            last = _describe(e)
            wait = 2 ** attempt
        if attempt < retries - 1:
            _pause(min(wait, 30) * (0.75 + random.random() / 2), cancel)
    raise FetchError(f"{last} after {retries} tries", status)


# ------------------------------------------------------------------ playlists
def parse_attrs(s):
    """Parse 'A=1,B="x,y",C=z' into a dict (handles quoted commas)."""
    out, key, inq, cur = {}, None, False, ""
    for ch in s + ",":
        if ch == '"':
            inq = not inq
        elif ch == "=" and not inq and key is None:
            key, cur = cur.strip(), ""
            continue
        elif ch == "," and not inq:
            if key is not None:
                out[key] = cur.strip().strip('"')
            key, cur = None, ""
            continue
        cur += ch
    return out


def pick_variant(text, base, quality, log=print):
    lines = [l.strip() for l in text.splitlines()]
    variants = []
    for i, line in enumerate(lines):
        if line.startswith("#EXT-X-STREAM-INF:"):
            attrs = parse_attrs(line.split(":", 1)[1])
            uri = next((l for l in lines[i + 1:] if l and not l.startswith("#")), None)
            if uri:
                bw = int(attrs.get("BANDWIDTH", 0) or 0)
                res = attrs.get("RESOLUTION", "?")
                try:
                    height = int(res.split("x")[1]) if "x" in res else 0
                except ValueError:
                    height = 0
                variants.append((bw, height, res, urljoin(base, uri), attrs.get("SUBTITLES")))
    if not variants:
        return None, None, None
    variants.sort(key=lambda v: v[:4])
    log("Available qualities: " + ", ".join(f"{v[2]} ({v[0] // 1000} kbps)" for v in variants))
    if quality == "worst":
        chosen = variants[0]
    elif str(quality).isdigit():
        target = int(quality)
        chosen = min(variants, key=lambda v: (abs(v[1] - target), -v[0]))
    else:
        chosen = variants[-1]
    log(f"Chosen: {chosen[2]} ({chosen[0] // 1000} kbps)")
    return chosen[3], chosen[2], chosen[4]


def parse_media(text, base):
    segments, key, seq = [], None, 0
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("#EXT-X-MEDIA-SEQUENCE:"):
            try:
                seq = int(line.split(":", 1)[1])
            except ValueError:
                pass
        elif line.startswith("#EXT-X-KEY:"):
            a = parse_attrs(line.split(":", 1)[1])
            method = a.get("METHOD", "NONE")
            if method == "NONE":
                key = None
            elif method == "AES-128":
                key = {"uri": urljoin(base, a["URI"]), "iv": a.get("IV")}
            else:
                raise UnsupportedError(f"encryption {method} (DRM) - this video can't be downloaded")
        elif line.startswith("#EXT-X-MAP:"):
            a = parse_attrs(line.split(":", 1)[1])
            segments.append((urljoin(base, a["URI"]), None, None))
        elif line and not line.startswith("#"):
            segments.append((urljoin(base, line), key, seq))
            seq += 1
    return segments


def decrypt(data, key_bytes, iv_hex, seq):
    try:
        from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
    except ImportError:
        raise UnsupportedError("stream is AES-128 encrypted: run  pip install cryptography")
    if iv_hex:
        iv = bytes.fromhex(iv_hex[2:] if iv_hex.lower().startswith("0x") else iv_hex)
    else:
        iv = seq.to_bytes(16, "big")
    if len(data) % 16:
        raise FetchError("encrypted piece has a wrong size (truncated)")
    d = Cipher(algorithms.AES(key_bytes), modes.CBC(iv)).decryptor()
    out = d.update(data) + d.finalize()
    return out[:-out[-1]] if out and 1 <= out[-1] <= 16 else out


def total_duration(text):
    d = 0.0
    for line in text.splitlines():
        if line.startswith("#EXTINF:"):
            try:
                d += float(line[8:].split(",")[0])
            except ValueError:
                pass
    return d


# ------------------------------------------------------------------ subtitles
SUB_EXTS = (".vtt", ".webvtt", ".srt")
_TS = r"(?:\d+:)?\d{1,2}:\d{2}[.,]\d{1,3}"


def subtitle_tracks(master_text, base, group=None):
    """Subtitle renditions listed in a master playlist (#EXT-X-MEDIA:TYPE=SUBTITLES).
    group: the chosen quality's SUBTITLES group; other groups are ignored."""
    tracks = []
    for line in master_text.splitlines():
        line = line.strip()
        if not line.startswith("#EXT-X-MEDIA:"):
            continue
        a = parse_attrs(line.split(":", 1)[1])
        if a.get("TYPE", "").upper() != "SUBTITLES" or not a.get("URI"):
            continue
        if group and a.get("GROUP-ID") and a["GROUP-ID"] != group:
            continue
        tracks.append({"url": urljoin(base, a["URI"]), "lang": a.get("LANGUAGE", ""),
                       "name": a.get("NAME", ""), "forced": a.get("FORCED", "").upper() == "YES",
                       "sdh": "describes-music-and-sound" in a.get("CHARACTERISTICS", "")})
    return tracks


def _clean_label(s):
    return re.sub(r"[^\w-]+", "-", s or "").strip("-_")[:24]


def track_label(t):
    label = _clean_label(t.get("lang")) or _clean_label(t.get("name"))
    if t.get("forced"):
        label += ".forced"
    elif t.get("sdh"):
        label += ".sdh"
    return label


def page_sub_label(url):
    """A label for a subtitle file the page loaded directly: its file name, if it's short and
    readable ('eng.vtt' -> 'eng'), else ''."""
    stem = os.path.splitext(url.split("?")[0].rstrip("/").rsplit("/", 1)[-1])[0]
    stem = _clean_label(stem)
    if not stem or len(stem) > 16 or re.search(r"\d{5,}|[0-9a-f]{10,}", stem, re.I):
        return ""
    return stem


def wanted(label, track, langs):
    """langs: list like ['en', 'tr']; empty = every language."""
    if not langs:
        return True
    cands = [(track.get("lang") or "").lower(), (track.get("name") or "").lower(), (label or "").lower()]
    return any(c and c.startswith(l) for l in langs for c in cands)  # 'en' matches en-US, eng, English


def _cue_blocks(text):
    """Cue blocks (timing line + text) of one WebVTT or SRT file, in order."""
    text = text.lstrip("﻿").replace("\r\n", "\n").replace("\r", "\n")
    out = []
    for block in re.split(r"\n\s*\n", text):
        lines = block.strip("\n").split("\n")
        i = next((k for k, l in enumerate(lines) if "-->" in l), None)
        if i is None:
            continue  # WEBVTT header, X-TIMESTAMP-MAP, NOTE, STYLE, REGION, SRT numbers...
        timing = lines[i].strip()
        body = "\n".join(lines[i + 1:]).strip()
        if body:
            out.append((timing, body))
    return out


def is_thumbnail_track(text):
    """Players use WebVTT files for seek-bar preview images too; those aren't subtitles."""
    cues = _cue_blocks(text)
    if not cues:
        return True
    pics = sum(1 for _, b in cues if re.search(r"\.(jpe?g|png|webp)(\?|#|$)|#xywh=", b, re.I))
    return pics > len(cues) / 2


def merge_cues(texts):
    """Join the cues of several pieces into one list, dropping repeats (a cue that spans
    two pieces is often included in both)."""
    seen, cues = set(), []
    for t in texts:
        for c in _cue_blocks(t):
            if c not in seen:
                seen.add(c)
                cues.append(c)
    return cues


def _srt_time(t):
    t = t.replace(",", ".")
    parts = t.split(":")
    if len(parts) == 2:
        parts.insert(0, "0")
    h, m, s = parts
    sec, _, ms = s.partition(".")
    return f"{int(h):02d}:{int(m):02d}:{int(sec):02d},{(ms + '000')[:3]}"


def to_srt(cues):
    out = []
    for timing, body in cues:
        m = re.match(rf"\s*({_TS})\s*-->\s*({_TS})", timing)
        if not m:
            continue
        body = re.sub(r"</?(c|v|i|b|u|ruby|rt|lang)(\.[^\s>]*)?(\s[^>]*)?>", lambda x: (
            x.group(0) if x.group(1) in ("i", "b", "u") and not x.group(2) else ""), body)
        body = re.sub(r"<\d[^>]*>", "", body)  # karaoke timestamps
        out.append(f"{len(out) + 1}\n{_srt_time(m.group(1))} --> {_srt_time(m.group(2))}\n{body}\n")
    return "\n".join(out)


def to_vtt(cues):
    def fix(timing):
        return re.sub(r"(\d),(\d)", r"\1.\2", timing)
    return "WEBVTT\n\n" + "\n".join(f"{fix(t)}\n{b}\n" for t, b in cues)


def fetch_subtitle(url, headers, retries=4, bw=None, cancel=None, skip=None):
    """Text of a subtitle track: a single .vtt/.srt file, or an HLS playlist of WebVTT pieces.
    skip: set; the piece URLs of playlists are added to it."""
    text = fetch(url, headers, retries=retries, bw=bw, cancel=cancel).decode("utf-8", "replace")
    if not text.lstrip("\ufeff").lstrip().startswith("#EXTM3U"):
        return [text]
    if "#EXT-X-STREAM-INF" in text:
        raise FetchError("subtitle link is a video playlist")
    pieces = [s[0] for s in parse_media(text, url)]
    if skip is not None:
        skip.update(p.split("?")[0] for p in pieces)
    return [fetch(p, headers, retries=retries, bw=bw, cancel=cancel).decode("utf-8", "replace") for p in pieces]


def fetch_subtitles(tracks, headers, bw=None, cancel=None, log=print, retries=4):
    """Download subtitle tracks into memory -> list of (label, cues).
    Done before the video pieces, while the link is still fresh; written to disk with
    write_subtitles() once the video is saved. Failures are logged, never raised."""
    got, skip, contents = [], set(), set()
    for t in tracks:
        if t["url"].split("?")[0] in skip:
            continue  # a piece of a subtitle playlist we already have
        name = t.get("label") or t["url"][-40:]
        try:
            texts = fetch_subtitle(t["url"], headers, retries=retries, bw=bw, cancel=cancel, skip=skip)
            if t.get("from_page") and all(is_thumbnail_track(x) for x in texts):
                continue
            cues = merge_cues(texts)
            if not cues:
                log(f"Subtitles: '{name}' had no text; skipped")
            elif tuple(cues) not in contents:  # not the same subtitle again (page + playlist)
                contents.add(tuple(cues))
                got.append((t.get("label") or "sub", cues))
        except Cancelled:
            raise
        except Exception as e:
            log(f"Warning: subtitle '{name}' could not be saved ({e})")
    return got


def write_subtitles(video_path, subs, fmt="srt", log=print):
    """Save (label, cues) pairs next to the video as <name>.<label>.srt. Returns the paths."""
    base = os.path.splitext(video_path)[0]
    saved, used = [], set()
    for label, cues in subs:
        name, n = label, 2
        while name in used:
            name, n = f"{label}{n}", n + 1
        used.add(name)
        path = f"{base}.{name}.{'vtt' if fmt == 'vtt' else 'srt'}"
        try:
            with open(path + ".tmp", "w", encoding="utf-8", newline="\n") as f:
                f.write(to_vtt(cues) if fmt == "vtt" else to_srt(cues))
            os.replace(path + ".tmp", path)
            saved.append(path)
        except OSError as e:
            log(f"Warning: couldn't write {os.path.basename(path)} ({e})")
    if saved:
        log("Subtitles saved: " + ", ".join(os.path.basename(p) for p in saved))
    return saved


# ------------------------------------------------------------------ download
def select_subtitles(sub_tracks, page_subs, sub_langs, headers, bw=None, cancel=None, log=print, retries=4):
    """Pick the wanted playlist tracks + subtitle files the page loaded, and fetch them."""
    langs = [l.strip().lower() for l in (sub_langs or []) if l.strip()]
    tracks = []
    for t in sub_tracks:
        t["label"] = track_label(t)
        if wanted(t["label"], t, langs):
            tracks.append(t)
    page_subs = list(dict.fromkeys(page_subs or []))
    if len(page_subs) > 8:  # that many files = pieces of a subtitle playlist, not separate tracks
        log(f"Subtitles: ignoring {len(page_subs)} subtitle pieces the page loaded")
        page_subs = []
    for i, u in enumerate(page_subs, 1):
        label = page_sub_label(u)
        t = {"url": u, "label": label or f"sub{i}", "from_page": True}
        if wanted(label, t, langs) or (not label and not langs):
            tracks.append(t)
    if not tracks:
        return []
    return fetch_subtitles(tracks, headers, bw=bw, cancel=cancel, log=log, retries=retries)


def _parts_dir(output, meta):
    """Folder that keeps finished pieces between runs; wiped if it belongs to another video."""
    out_dir = os.path.dirname(os.path.abspath(output))
    try:
        os.makedirs(out_dir, exist_ok=True)
    except OSError as e:
        raise OutputError(f"can't create folder {out_dir}: {e}")
    tmpdir = output + ".parts"
    meta_path = os.path.join(tmpdir, "meta.json")
    if os.path.isdir(tmpdir):
        try:
            with open(meta_path) as f:
                old = json.load(f)
        except Exception:
            old = None
        if old != meta:
            shutil.rmtree(tmpdir, ignore_errors=True)
    try:
        os.makedirs(tmpdir, exist_ok=True)
        with open(meta_path, "w") as f:
            json.dump(meta, f)
    except OSError as e:
        raise OutputError(f"can't write to {tmpdir}: {e}")
    return tmpdir


def _save(path, data):
    try:
        with open(path + ".tmp", "wb") as f:
            f.write(data)
        os.replace(path + ".tmp", path)
    except OSError as e:
        raise OutputError(f"can't write to disk: {e}")


def _get_pieces(count, part, get_piece, threads, retries, progress, cancel, log):
    """Download pieces 0..count-1 in parallel (skipping saved ones), with a slower second
    pass for the ones that failed. get_piece(i, tries) saves piece i to part(i)."""
    def saved(i):
        return os.path.exists(part(i)) and os.path.getsize(part(i)) > 0

    have = sum(1 for i in range(count) if saved(i))
    if have:
        log(f"Resuming: {have} of {count} pieces already downloaded")
    done_count = [have]
    count_lock = threading.Lock()
    reported = set()
    if progress:
        progress(have, count)

    def one(i, tries):
        if not saved(i):
            get_piece(i, tries)

    def run_pass(indices, n_threads, tries):
        failed = {}
        with cf.ThreadPoolExecutor(max_workers=n_threads) as ex:
            futs = {ex.submit(one, i, tries): i for i in indices}
            try:
                for fut in cf.as_completed(futs):
                    i = futs[fut]
                    try:
                        fut.result()
                    except (OutputError, UnsupportedError, Cancelled):
                        raise
                    except Exception as e:
                        failed[i] = str(e)
                        with count_lock:  # say what goes wrong, without flooding the log
                            if len(reported) < 3 and str(e) not in reported:
                                reported.add(str(e))
                                log(f"piece {i + 1} of {count} failed: {e} (will be tried again)")
                        continue
                    with count_lock:
                        done_count[0] += 1
                        d = done_count[0]
                    if progress:
                        progress(d, count)
            except BaseException:
                if cancel is not None:
                    cancel.set()
                ex.shutdown(wait=True, cancel_futures=True)
                raise
        return failed

    failed = run_pass([i for i in range(count) if not saved(i)], threads, retries)
    if failed:
        log(f"{len(failed)} pieces failed; trying them again slowly...")
        for _ in range(15):
            if cancel is not None and cancel.is_set():
                raise Cancelled("cancelled")
            time.sleep(0.2)
        failed = run_pass(sorted(failed), max(1, threads // 4), retries + 2)
    if failed:
        first = next(iter(failed.values()))
        expired = any(s in first for s in ("401", "403", "expired", "web page"))
        raise SegmentsError(f"{len(failed)} of {count} pieces could not be downloaded "
                            f"({first}). Progress is saved; running again resumes."
                            + (" The link has probably expired - get a fresh one." if expired else ""))


def _join(part, count, dest):
    try:
        with open(dest, "wb") as out:
            for i in range(count):
                with open(part(i), "rb") as f:
                    shutil.copyfileobj(f, out)
    except OSError as e:
        raise OutputError(f"can't write the final file (disk full?): {e}")


def download(url, output, headers, quality="best", threads=8, retries=6, bw=None,
             log=print, progress=None, cancel=None, subs=True, sub_langs=None, sub_format="srt",
             page_subs=None):
    """Download one HLS stream to `output`. Returns the saved file path.

    bw:        shared Bandwidth (limit + meter); None = unlimited, unmetered
    progress:  callback(done_pieces, total_pieces) after every piece
    cancel:    threading.Event; set it to stop (raises Cancelled, progress is kept)
    subs:      also save the stream's subtitles next to the video (never fails the video)
    sub_langs: e.g. ['en', 'tr'] to keep only those; None/empty = all
    page_subs: URLs of subtitle files the page loaded directly (outside the playlist)
    Raises a DLError subclass on failure.
    """
    threads = max(1, int(threads))
    try:
        text = fetch(url, headers, retries=retries, cancel=cancel).decode("utf-8", "replace")
    except FetchError as e:
        raise PlaylistError(f"could not read the playlist: {e}")
    if not text.lstrip().startswith("#EXTM3U"):
        raise PlaylistError("the link did not return a playlist (expired token or missing referer?)")
    variant, _res, sub_group = pick_variant(text, url, quality, log)
    sub_tracks = subtitle_tracks(text, url, sub_group) if subs else []
    if variant:
        url = variant
        try:
            text = fetch(url, headers, retries=retries, cancel=cancel).decode("utf-8", "replace")
        except FetchError as e:
            raise PlaylistError(f"could not read the chosen quality's playlist: {e}")
        if not text.lstrip().startswith("#EXTM3U"):
            raise PlaylistError("the quality playlist was not valid")
    if "#EXT-X-ENDLIST" not in text:
        log("Warning: looks like a live stream; only current segments will be saved.")

    segments = parse_media(text, url)
    if not segments:
        raise PlaylistError("no video pieces found in playlist")
    sub_data = (select_subtitles(sub_tracks, page_subs, sub_langs, headers, bw, cancel, log, min(retries, 4))
                if subs else [])
    log(f"{len(segments)} segments, {threads} connections")

    tmpdir = _parts_dir(output, {"count": len(segments), "duration": round(total_duration(text), 1)})

    def part(i):
        return os.path.join(tmpdir, f"{i:06d}")

    keys, key_lock = {}, threading.Lock()

    def get_key(uri):
        with key_lock:
            if uri not in keys:
                k = fetch(uri, headers, retries=retries, cancel=cancel)
                if len(k) != 16:
                    raise FetchError(f"bad decryption key ({len(k)} bytes)", permanent=True)
                keys[uri] = k
            return keys[uri]

    def get_segment(i, tries):
        seg_url, key, seq = segments[i]
        data = fetch(seg_url, headers, retries=tries, media=True, bw=bw, cancel=cancel)
        if key:
            data = decrypt(data, get_key(key["uri"]), key["iv"], seq)
        _save(part(i), data)

    _get_pieces(len(segments), part, get_segment, threads, retries, progress, cancel, log)

    final_ts = output if not output.lower().endswith(".mp4") else output[:-4] + ".ts"
    tmp_out = final_ts + ".merging"
    _join(part, len(segments), tmp_out)

    if output.lower().endswith(".mp4") and shutil.which("ffmpeg"):
        r = subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i", tmp_out, "-c", "copy",
                            "-f", "mp4", output + ".tmp"], capture_output=True, text=True)
        if r.returncode == 0 and os.path.exists(output + ".tmp") and os.path.getsize(output + ".tmp") > 0:
            os.replace(output + ".tmp", output)
            os.remove(tmp_out)
            result = output
        else:
            if os.path.exists(output + ".tmp"):
                os.remove(output + ".tmp")
            os.replace(tmp_out, final_ts)
            result = final_ts
            log("MP4 conversion failed; kept the .ts file instead (plays fine in VLC).")
    else:
        os.replace(tmp_out, final_ts)
        result = final_ts
        if output.lower().endswith(".mp4"):
            log("ffmpeg not found; saved as .ts instead (plays fine in VLC).")
    shutil.rmtree(tmpdir, ignore_errors=True)

    if sub_data:
        write_subtitles(result, sub_data, sub_format, log=log)
    return result


# ------------------------------------------------------------------ direct video files
VIDEO_EXTS = (".mp4", ".m4v", ".webm", ".mkv", ".mov", ".ogv", ".avi", ".flv")
CTYPE_EXT = {"video/mp4": ".mp4", "video/x-m4v": ".m4v", "video/webm": ".webm", "video/x-matroska": ".mkv",
             "video/quicktime": ".mov", "video/ogg": ".ogv", "video/x-msvideo": ".avi", "video/x-flv": ".flv"}
FILE_PIECE = 4 * 1024 * 1024
MB = 1024 * 1024


def is_video_file_url(url):
    return url.split("?")[0].split("#")[0].lower().endswith(VIDEO_EXTS)


def fmt_size(n):
    return f"{n / 1e9:.2f} GB" if n >= 1e9 else f"{n / 1e6:.1f} MB"


def sniff(head):
    """What a file is, from its first bytes: a video extension ('.mp4', '.webm', ...), 'hls' for a
    playlist, 'page' for HTML/JSON/XML, or None if unknown. Servers often send a wrong
    Content-Type for links without an extension, so the bytes are trusted over the header."""
    h = bytes(head[:1024])
    if h[4:8] in (b"ftyp", b"moov", b"mdat", b"free", b"skip", b"wide"):
        return ".mov" if h[8:10] == b"qt" else ".mp4"
    if h[:4] == b"\x1a\x45\xdf\xa3":
        return ".mkv" if b"matroska" in h[:64] else ".webm"
    if h[:3] == b"FLV":
        return ".flv"
    if h[:4] == b"RIFF" and h[8:11] == b"AVI":
        return ".avi"
    if h[:4] == b"OggS":
        return ".ogv"
    if h[:1] == b"\x47" and (len(h) < 189 or h[188:189] == b"\x47"):
        return ".ts"
    t = h.lstrip(b"\xef\xbb\xbf \t\r\n")[:16].lower()
    if t.startswith(b"#extm3u"):
        return "hls"
    if t.startswith((b"<", b"{", b"[")):
        return "page"
    return None


def file_problem(info, allow_audio=True):
    """Why a probed link isn't a downloadable video file, or None if it is."""
    kind, ctype = info.get("kind"), info.get("ctype", "")
    if kind in VIDEO_EXTS + (".ts",):
        return None
    if kind == "hls" or "mpegurl" in ctype:
        return "this link is an HLS playlist, not a video file"
    if kind == "page" or ctype.startswith("text/html"):
        return f"got a web page instead of video (blocked or expired; {ctype or 'no type'})"
    bad = ("text/", "application/json", "application/xml", "image/") + (() if allow_audio else ("audio/",))
    if ctype.startswith(bad):
        return f"the link isn't a video file ({ctype})"
    return None


def probe_file(url, headers, retries=4, cancel=None):
    """Size, type and split-download support of a video file. Asks for the file the way a browser's
    <video> does (Range: bytes=0-) but reads only the first 1 KB.
    -> {"size", "ranges", "ctype", "kind"} (kind: see sniff())"""
    last = None
    for attempt in range(retries):
        if cancel is not None and cancel.is_set():
            raise Cancelled("cancelled")
        try:
            req = urllib.request.Request(url, headers=dict(headers, Range="bytes=0-"))
            with urllib.request.urlopen(req, timeout=30) as r:
                ctype = (r.headers.get("Content-Type") or "").split(";")[0].strip().lower()
                head = r.read(1024)
                info = {"ctype": ctype, "kind": sniff(head)}
                if r.status == 206:
                    m = re.search(r"/(\d+)\s*$", r.headers.get("Content-Range") or "")
                    info.update(size=int(m.group(1)) if m else None, ranges=bool(m))
                else:
                    cl = r.headers.get("Content-Length") or ""
                    info.update(size=int(cl) if cl.isdigit() else None,
                                ranges=cl.isdigit() and "bytes" in (r.headers.get("Accept-Ranges") or "").lower())
                if info["kind"] == "page" or (ctype.startswith("text/html") and info["kind"] is None):
                    raise FetchError(file_problem(info))
                return info
        except urllib.error.HTTPError as e:
            last = _describe(e)
            if e.code in (401, 403, 404, 410) and attempt >= 1:
                break
        except Cancelled:
            raise
        except Exception as e:
            last = str(e) if isinstance(e, FetchError) else _describe(e)
        if attempt < retries - 1:
            _pause(min(2 ** attempt, 15), cancel)
    raise FetchError(f"{last} (link expired or access refused?)" if last and ("403" in last or "401" in last)
                     else str(last))


def _stream_whole(url, output, headers, size, retries, bw, progress, cancel):
    """One connection, start to end: for servers that don't allow split downloads."""
    tmp = output + ".part"
    last = None
    for attempt in range(retries):
        if cancel is not None and cancel.is_set():
            raise Cancelled("cancelled")
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=30) as r:
                if "text/html" in (r.headers.get("Content-Type") or "").lower():
                    raise FetchError("got a web page instead of video (blocked or expired)")
                cl = r.headers.get("Content-Length") or ""
                total = size or (int(cl) if cl.isdigit() else 0)
                got = 0
                try:
                    f = open(tmp, "wb")
                except OSError as e:
                    raise OutputError(f"can't write to disk: {e}")
                with f:
                    while True:
                        if cancel is not None and cancel.is_set():
                            raise Cancelled("cancelled")
                        c = r.read(CHUNK)
                        if not c:
                            break
                        try:
                            f.write(c)
                        except OSError as e:
                            raise OutputError(f"can't write to disk: {e}")
                        got += len(c)
                        if bw is not None:
                            bw.consume(len(c))
                        if progress and total:
                            progress(min(got, total) // MB, max(1, total // MB))
            if total and got < total:
                raise FetchError(f"connection ended early ({fmt_size(got)} of {fmt_size(total)})")
            if not got:
                raise FetchError("empty response")
            os.replace(tmp, output)
            return
        except (Cancelled, OutputError):
            raise
        except urllib.error.HTTPError as e:
            last = _describe(e)
            if e.code in (401, 403, 404, 410) and attempt >= 1:
                break
        except Exception as e:
            last = str(e) if isinstance(e, FetchError) else _describe(e)
        if attempt < retries - 1:
            _pause(min(2 ** attempt, 30), cancel)
    expired = last and any(x in last for x in ("401", "403", "expired", "web page"))
    raise SegmentsError(f"the video file could not be downloaded ({last})"
                        + (". The link has probably expired - get a fresh one." if expired else ""))


def download_file(url, output, headers, threads=8, retries=6, bw=None, log=print, progress=None,
                  cancel=None, subs=True, sub_langs=None, sub_format="srt", page_subs=None,
                  piece_size=FILE_PIECE, **_ignored):
    """Download a direct video file (an .mp4 an HTML5 <video> plays, not HLS) the way a download
    manager does: split into pieces fetched over several connections with byte ranges, resumable.
    The output's extension follows the file's real type (.mp4, .webm, ...). Returns the saved path."""
    threads = max(1, int(threads))
    try:
        info = probe_file(url, headers, retries=min(retries, 4), cancel=cancel)
    except FetchError as e:
        raise PlaylistError(f"could not read the video file: {e}")
    problem = file_problem(info)
    if problem:
        raise PlaylistError(problem)
    path_ext = os.path.splitext(url.split("?")[0])[1].lower()
    ext = (info["kind"] if info["kind"] in VIDEO_EXTS + (".ts",) else None) or CTYPE_EXT.get(info["ctype"]) \
        or (path_ext if path_ext in VIDEO_EXTS else ".mp4")
    base, old_ext = os.path.splitext(output)
    if old_ext.lower() in VIDEO_EXTS + (".ts", ""):
        output = base + ext
    sub_data = select_subtitles([], page_subs, sub_langs, headers, bw, cancel, log, min(retries, 4)) if subs else []

    size = info["size"]
    if size and info["ranges"]:
        n = max(1, -(-size // piece_size))
        log(f"Direct video file: {fmt_size(size)} in {n} pieces, {threads} connections")
        tmpdir = _parts_dir(output, {"size": size, "piece": piece_size})

        def part(i):
            return os.path.join(tmpdir, f"{i:06d}")

        def get_piece(i, tries):
            first = i * piece_size
            data = fetch(url, headers, retries=tries, media=True, bw=bw, cancel=cancel,
                         rng=(first, min(size, first + piece_size) - 1))
            _save(part(i), data)

        _get_pieces(n, part, get_piece, threads, retries, progress, cancel, log)
        _join(part, n, output + ".joining")
        os.replace(output + ".joining", output)
        shutil.rmtree(tmpdir, ignore_errors=True)
    else:
        log("Direct video file" + (f": {fmt_size(size)}" if size else "")
            + " - the server doesn't allow split downloads, so 1 connection is used")
        _stream_whole(url, output, headers, size, retries, bw, progress, cancel)

    if sub_data:
        write_subtitles(output, sub_data, sub_format, log=log)
    return output


def download_any(url, output, headers, kind="hls", **kw):
    """kind: 'hls' (an .m3u8 playlist) or 'file' (a direct video file)."""
    if kind == "file":
        return download_file(url, output, headers, **kw)
    return download(url, output, headers, **kw)


# ------------------------------------------------------------------ CLI
_print_lock = threading.Lock()


def emit(line):
    with _print_lock:
        print(line, flush=True)


def event(**kw):
    emit("@@ " + json.dumps(kw))


def read_control(path):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def add_sub_args(p):
    p.add_argument("--no-subs", action="store_true", help="don't save subtitles")
    p.add_argument("--sub-langs", default="", help="only these subtitle languages, e.g. en,tr (default: all)")
    p.add_argument("--sub-format", choices=("srt", "vtt"), default="srt", help="subtitle file format (default srt)")


def sub_kwargs(args):
    return {"subs": not args.no_subs, "sub_format": args.sub_format,
            "sub_langs": [l for l in args.sub_langs.split(",") if l.strip()]}


def sub_cli_flags(args):
    """The same subtitle options, as command-line flags for another script."""
    f = ["--sub-format", args.sub_format]
    if args.no_subs:
        f.append("--no-subs")
    if args.sub_langs:
        f += ["--sub-langs", args.sub_langs]
    return f


def main():
    p = argparse.ArgumentParser(description="Download an HLS stream or a direct video file to one file.")
    p.add_argument("url", help=".m3u8 URL (master or media playlist), or a direct video file with --direct")
    p.add_argument("-o", "--output", default="video.ts")
    p.add_argument("--referer")
    p.add_argument("--cookie")
    p.add_argument("--user-agent")
    p.add_argument("--header", action="append", default=[], metavar='"NAME: VALUE"',
                   help="extra request header, repeatable (stream_grab passes on what the browser sent)")
    p.add_argument("--quality", default="best", help="best, worst, or a height like 720")
    p.add_argument("--threads", type=int, default=8, help="connections at the same time")
    p.add_argument("--limit", type=float, default=0, help="speed limit in Mbps (0 = none)")
    p.add_argument("--retries", type=int, default=6, help="tries per request")
    p.add_argument("--control", help="JSON file with {\"limit_mbps\": X}, re-read every second")
    p.add_argument("--events", action="store_true", help="machine-readable progress lines")
    add_sub_args(p)
    p.add_argument("--direct", action="store_true",
                   help="the link is a direct video file (.mp4 etc.), not an .m3u8 playlist; "
                        "automatic when the link ends in a video extension")
    p.add_argument("--sub", action="append", default=[], metavar="URL",
                   help="extra subtitle file to save (.vtt/.srt or a subtitle playlist); repeatable")
    args = p.parse_args()

    bw = Bandwidth(Bandwidth.mbps_to_bytes(args.limit))
    cancel = threading.Event()
    finished = threading.Event()
    state = {"done": 0, "total": 0}
    last_line = [0.0]

    def on_progress(done, total):
        state["done"], state["total"] = done, total
        if args.events:
            return  # the reporter thread sends progress once per second
        now = time.monotonic()
        if now - last_line[0] >= 0.3 or done == total:
            last_line[0] = now
            with _print_lock:
                print(f"\r  {done}/{total} ({100 * done // max(total, 1)}%)  {fmt_rate(bw.rate())}   ",
                      end="", flush=True)

    def reporter():
        while not finished.wait(1.0):
            if args.control:
                c = read_control(args.control)
                if c and "limit_mbps" in c:
                    new = Bandwidth.mbps_to_bytes(c["limit_mbps"])
                    if abs(new - bw.limit) > 1:
                        bw.set_limit_mbps(c["limit_mbps"])
                        emit(f"Speed limit changed to {c['limit_mbps'] or 'no limit'}"
                             + (" Mbps" if c["limit_mbps"] else ""))
            if args.events:
                event(ev="rate", bps=round(bw.rate()), total=bw.total, limit=round(bw.limit))
                if state["total"]:
                    event(ev="prog", done=state["done"], total=state["total"])

    threading.Thread(target=reporter, daemon=True).start()
    headers = make_headers(args.referer, args.cookie, args.user_agent, parse_header_args(args.header))
    if args.limit:
        emit(f"Speed limit: {args.limit:g} Mbps")
    try:
        kind = "file" if args.direct or is_video_file_url(args.url) else "hls"
        result = download_any(args.url, args.output, headers, kind, quality=args.quality, threads=args.threads,
                              retries=args.retries, bw=bw, log=emit, progress=on_progress, cancel=cancel,
                              page_subs=args.sub, **sub_kwargs(args))
        finished.set()
        if not args.events:
            print()
        if args.events:
            event(ev="prog", done=state["total"], total=state["total"])
            event(ev="rate", bps=0, total=bw.total, limit=round(bw.limit))
        emit("Done: " + result)
    except KeyboardInterrupt:
        cancel.set()
        finished.set()
        emit("\nERROR: cancelled (progress saved; run again to resume)")
        sys.exit(130)
    except DLError as e:
        finished.set()
        if not args.events:
            print()
        if args.events:
            event(ev="rate", bps=0, total=bw.total, limit=round(bw.limit))
        emit(f"ERROR: {e}")
        sys.exit(e.code)


if __name__ == "__main__":
    main()
