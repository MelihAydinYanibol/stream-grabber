#!/usr/bin/env python3
"""
hls_download.py - download an HLS (.m3u8) stream the way a download manager does.

Usage:
  python hls_download.py URL -o video.mp4 [--referer URL] [--cookie "a=b; c=d"]
                         [--user-agent UA] [--quality best|worst|720]
                         [--threads 8] [--limit 20] [--retries 6]

  --threads N   connections used at the same time for this video (default 8)
  --limit X     speed limit in megabits per second (Mbps); 0 = no limit
  --control F   JSON file checked every second; {"limit_mbps": 10} changes the
                limit while downloading (used by the app)
  --events      print machine-readable progress lines (used by the app)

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
def make_headers(referer=None, cookie=None, user_agent=None):
    h = {"User-Agent": user_agent or DEFAULT_UA, "Accept": "*/*"}
    if referer:
        h["Referer"] = referer
        parts = referer.split("/")
        if len(parts) >= 3:
            h["Origin"] = "/".join(parts[:3])
    if cookie:
        h["Cookie"] = cookie
    return h


def _describe(e):
    if isinstance(e, urllib.error.HTTPError):
        return f"HTTP {e.code}"
    if isinstance(e, urllib.error.URLError):
        return f"network error ({e.reason})"
    if isinstance(e, TimeoutError) or "timed out" in str(e):
        return "timed out"
    return f"{e.__class__.__name__}: {e}"


def fetch(url, headers, retries=6, media=False, timeout=30, bw=None, cancel=None):
    """GET with retries, read in chunks (so speed limit + meter work smoothly).
    media=True rejects HTML error pages served instead of video."""
    last, status = None, None
    for attempt in range(retries):
        if cancel is not None and cancel.is_set():
            raise Cancelled("cancelled")
        try:
            req = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(req, timeout=timeout) as r:
                ctype = (r.headers.get("Content-Type") or "").lower()
                expected = r.headers.get("Content-Length")
                parts = []
                while True:
                    if cancel is not None and cancel.is_set():
                        raise Cancelled("cancelled")
                    c = r.read(CHUNK)
                    if not c:
                        break
                    parts.append(c)
                    if bw is not None:
                        bw.consume(len(c))
                data = b"".join(parts)
            if expected and expected.isdigit() and len(data) < int(expected):
                raise FetchError(f"incomplete ({len(data)} of {expected} bytes)")
            if media and ("text/html" in ctype or data[:15].lstrip().lower().startswith((b"<!doctype", b"<html"))):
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
            last, status = str(e), e.status
            wait = 2 ** attempt
        except Exception as e:  # timeouts, resets, DNS hiccups
            last = _describe(e)
            wait = 2 ** attempt
        if attempt < retries - 1:
            end = time.time() + min(wait, 30) * (0.75 + random.random() / 2)
            while time.time() < end:
                if cancel is not None and cancel.is_set():
                    raise Cancelled("cancelled")
                time.sleep(0.2)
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
                variants.append((bw, height, res, urljoin(base, uri)))
    if not variants:
        return None, None
    variants.sort()
    log("Available qualities: " + ", ".join(f"{res} ({bw // 1000} kbps)" for bw, h, res, _ in variants))
    if quality == "worst":
        chosen = variants[0]
    elif str(quality).isdigit():
        target = int(quality)
        chosen = min(variants, key=lambda v: (abs(v[1] - target), -v[0]))
    else:
        chosen = variants[-1]
    log(f"Chosen: {chosen[2]} ({chosen[0] // 1000} kbps)")
    return chosen[3], chosen[2]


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


# ------------------------------------------------------------------ download
def download(url, output, headers, quality="best", threads=8, retries=6, bw=None,
             log=print, progress=None, cancel=None):
    """Download one HLS stream to `output`. Returns the saved file path.

    bw:       shared Bandwidth (limit + meter); None = unlimited, unmetered
    progress: callback(done_pieces, total_pieces) after every piece
    cancel:   threading.Event; set it to stop (raises Cancelled, progress is kept)
    Raises a DLError subclass on failure.
    """
    threads = max(1, int(threads))
    try:
        text = fetch(url, headers, retries=retries, cancel=cancel).decode("utf-8", "replace")
    except FetchError as e:
        raise PlaylistError(f"could not read the playlist: {e}")
    if not text.lstrip().startswith("#EXTM3U"):
        raise PlaylistError("the link did not return a playlist (expired token or missing referer?)")
    variant, _res = pick_variant(text, url, quality, log)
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
    log(f"{len(segments)} segments, {threads} connections")

    out_dir = os.path.dirname(os.path.abspath(output))
    try:
        os.makedirs(out_dir, exist_ok=True)
    except OSError as e:
        raise OutputError(f"can't create folder {out_dir}: {e}")

    tmpdir = output + ".parts"
    meta = {"count": len(segments), "duration": round(total_duration(text), 1)}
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

    def part(i):
        return os.path.join(tmpdir, f"{i:06d}")

    have = sum(1 for i in range(len(segments)) if os.path.exists(part(i)) and os.path.getsize(part(i)) > 0)
    if have:
        log(f"Resuming: {have} of {len(segments)} pieces already downloaded")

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
        path = part(i)
        if os.path.exists(path) and os.path.getsize(path) > 0:
            return
        seg_url, key, seq = segments[i]
        data = fetch(seg_url, headers, retries=tries, media=True, bw=bw, cancel=cancel)
        if key:
            data = decrypt(data, get_key(key["uri"]), key["iv"], seq)
        try:
            with open(path + ".tmp", "wb") as f:
                f.write(data)
            os.replace(path + ".tmp", path)
        except OSError as e:
            raise OutputError(f"can't write to disk: {e}")

    done_count = [have]
    count_lock = threading.Lock()
    if progress:
        progress(have, len(segments))

    def run_pass(indices, n_threads, tries):
        failed = {}
        with cf.ThreadPoolExecutor(max_workers=n_threads) as ex:
            futs = {ex.submit(get_segment, i, tries): i for i in indices}
            try:
                for fut in cf.as_completed(futs):
                    i = futs[fut]
                    try:
                        fut.result()
                    except (OutputError, UnsupportedError, Cancelled):
                        raise
                    except Exception as e:
                        failed[i] = str(e)
                        continue
                    with count_lock:
                        done_count[0] += 1
                        d = done_count[0]
                    if progress:
                        progress(d, len(segments))
            except BaseException:
                if cancel is not None:
                    cancel.set()
                ex.shutdown(wait=True, cancel_futures=True)
                raise
        return failed

    todo = [i for i in range(len(segments)) if not (os.path.exists(part(i)) and os.path.getsize(part(i)) > 0)]
    failed = run_pass(todo, threads, retries)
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
        raise SegmentsError(f"{len(failed)} of {len(segments)} pieces could not be downloaded "
                            f"({first}). Progress is saved; running again resumes."
                            + (" The link has probably expired - get a fresh one." if expired else ""))

    final_ts = output if not output.lower().endswith(".mp4") else output[:-4] + ".ts"
    tmp_out = final_ts + ".merging"
    try:
        with open(tmp_out, "wb") as out:
            for i in range(len(segments)):
                with open(part(i), "rb") as f:
                    shutil.copyfileobj(f, out)
    except OSError as e:
        raise OutputError(f"can't write the final file (disk full?): {e}")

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
    return result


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


def main():
    p = argparse.ArgumentParser(description="Download an HLS stream to one file.")
    p.add_argument("url", help=".m3u8 URL (master or media playlist)")
    p.add_argument("-o", "--output", default="video.ts")
    p.add_argument("--referer")
    p.add_argument("--cookie")
    p.add_argument("--user-agent")
    p.add_argument("--quality", default="best", help="best, worst, or a height like 720")
    p.add_argument("--threads", type=int, default=8, help="connections at the same time")
    p.add_argument("--limit", type=float, default=0, help="speed limit in Mbps (0 = none)")
    p.add_argument("--retries", type=int, default=6, help="tries per request")
    p.add_argument("--control", help="JSON file with {\"limit_mbps\": X}, re-read every second")
    p.add_argument("--events", action="store_true", help="machine-readable progress lines")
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
    headers = make_headers(args.referer, args.cookie, args.user_agent)
    if args.limit:
        emit(f"Speed limit: {args.limit:g} Mbps")
    try:
        result = download(args.url, args.output, headers, args.quality, args.threads, args.retries,
                          bw=bw, log=emit, progress=on_progress, cancel=cancel)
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
