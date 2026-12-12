#!/usr/bin/env python3
"""
stream_grab.py - open a video page in a real browser, catch every video the page
requests (ads included) - HLS .m3u8 streams and direct video files (.mp4 ... played by an
HTML5 <video>) - pick the real video, and download it with hls_download.py.
No DevTools needed.

Setup (once):
  pip install playwright cryptography
  python -m playwright install chromium        # or use your installed Chrome: --chrome

Usage:
  python stream_grab.py PAGE_URL --show -o video.mp4
      Opens a browser window. Click through the steps, sit through / skip the ads,
      and let the real video start playing. Then close the window or press Enter
      in this terminal. The tool picks the longest stream it saw (ads are short).

  python stream_grab.py PAGE_URL -o video.mp4
      Fully automatic (no window): tries to press play, skip ads and keep going.
      Only works if the page has no extra steps that need you.

Options:
  --quality 720      height to download (best / worst / a number)
  --match vidmoly    only consider streams whose URL contains this text
  --min-length 120   ignore streams shorter than this many seconds (default 90)
  --min-size 20      video files whose length can't be measured: ignore ones smaller than
                     this many MB (default 20; ads are small)
  --pick             list all streams found and let you choose
  --print-only       show the chosen link + headers, don't download
  --threads 8        connections used for the download
  --limit 20         speed limit in Mbps (0 = no limit)
  --no-subs          don't save subtitles (saved by default when there are any)
  --sub-langs en,tr  only these subtitle languages
  --sub-format vtt   subtitle format (default srt)
Keep hls_download.py in the same folder.
"""
import argparse
import os
import shutil
import subprocess
import sys
import threading
import time

from playwright.sync_api import sync_playwright

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import hls_download as hd  # noqa: E402

PLAY_SELECTORS = (".jw-icon-display", ".vjs-big-play-button", ".plyr__control--overlaid",
                  "button[aria-label*='Play' i]")
SKIP_SELECTORS = (".jw-skip", ".videoAdUiSkipButton", ".ytp-ad-skip-button",
                  "button:has-text('Skip')", "button:has-text('Geç')",
                  "[class*='skip' i]:visible")


def poke(page):
    """Try to start playback and skip ads in every frame."""
    for frame in page.frames:
        try:
            frame.evaluate("""() => {
                document.querySelectorAll('video').forEach(v => {
                    v.muted = true; if (v.paused) v.play().catch(()=>{}); });
                if (window.jwplayer) { try { const p = jwplayer();
                    p.setMute(true); if (p.getState() !== 'playing') p.play(); } catch (e) {} }
            }""")
        except Exception:
            pass
        for sel in SKIP_SELECTORS + PLAY_SELECTORS:
            try:
                el = frame.query_selector(sel)
                if el and el.is_visible():
                    el.click(timeout=1000)
            except Exception:
                pass


def launch_browser(p, launch):
    """Start the browser, turning Playwright's long errors into a clear message."""
    try:
        return p.chromium.launch(**launch)
    except Exception as e:
        msg = str(e)
        if "Executable doesn't exist" in msg or "playwright install" in msg:
            fail("the browser isn't installed. Run:  python -m playwright install chromium"
                 "  (or use --chrome to use your installed Google Chrome)", 6)
        if "chrome" in launch.get("channel", "") and ("not found" in msg.lower() or "distribution" in msg.lower()):
            fail("Google Chrome wasn't found. Install it, or run without --chrome.", 6)
        if "DISPLAY" in msg or "headed" in msg.lower():
            fail("can't open a visible browser window here. Run without --show.", 6)
        fail("the browser could not start: " + msg.splitlines()[0][:200], 6)


def fail(msg, code=1):
    print("ERROR: " + msg, flush=True)
    sys.exit(code)


def is_sub_url(u):
    return u.split("?")[0].split("#")[0].lower().endswith(hd.SUB_EXTS)


AUDIO_EXTS = (".mp3", ".m4a", ".aac", ".ogg", ".oga", ".opus", ".wav", ".flac")
NOT_FILES = AUDIO_EXTS + hd.SUB_EXTS + (".ts", ".m4s", ".mpd", ".m3u8", ".js", ".json", ".html")


def stream_kind(req):
    """'hls' for an .m3u8 playlist, 'file' for a direct video file the page's <video> plays,
    None for anything else."""
    u = req.url
    if not u.startswith(("http://", "https://")):
        return None
    path = u.split("?")[0].split("#")[0].lower()
    if ".m3u8" in path:
        return "hls"
    try:
        rtype = req.resource_type
    except Exception:
        rtype = ""
    if rtype in ("xhr", "fetch", "script", "stylesheet", "image", "font"):
        return None  # pieces fetched by a JavaScript player (HLS/DASH), not a whole file
    if rtype == "media" and not path.endswith(NOT_FILES):
        return "file"  # whatever a <video> element loads, even without a file extension
    if path.endswith(hd.VIDEO_EXTS):
        return "file"
    return None


DURATIONS_JS = """() => Array.from(document.querySelectorAll('video'))
    .map(v => [v.currentSrc || v.src || '', isFinite(v.duration) ? v.duration : 0])"""


def collect_durations(ctx, durs):
    """Ask every <video> element on the page (all frames) how long its video is."""
    for pg in list(ctx.pages):
        for fr in list(pg.frames):
            try:
                for src, d in fr.evaluate(DURATIONS_JS):
                    if src.startswith("http") and d > 0:
                        durs[src] = d
            except Exception:
                pass


def probe_duration(url, headers):
    """Length of a video file via ffprobe (reads only its header), or 0."""
    exe = shutil.which("ffprobe")
    if not exe:
        return 0
    ua = next((v for k, v in headers.items() if k.lower() == "user-agent"), None)
    hdr = "".join(f"{k}: {v}\r\n" for k, v in headers.items() if k.lower() != "user-agent")
    try:
        r = subprocess.run([exe, "-v", "error", "-headers", hdr] + (["-user_agent", ua] if ua else []) + ["-show_entries", "format=duration",
                            "-of", "default=nw=1:nk=1", url], capture_output=True, text=True, timeout=25)
        return float(r.stdout.strip().splitlines()[0])
    except Exception:
        return 0


def capture(args):
    found = {}  # url -> {"headers":..., "frame":..., "t":..., "kind": "hls" | "file"}
    subs = []   # subtitle files the page loaded directly (player caption tracks)
    durs = {}   # video file url -> length in seconds, as the page's <video> reports it
    cookies = []
    stop = threading.Event()

    if args.show:
        def wait_enter():
            try:
                input()
            except EOFError:
                return
            stop.set()
        threading.Thread(target=wait_enter, daemon=True).start()

    with sync_playwright() as p:
        launch = {"headless": not args.show}
        if args.chrome:
            launch["channel"] = "chrome"
        browser = launch_browser(p, launch)
        ctx = browser.new_context(viewport=None if args.show else {"width": 1280, "height": 720})
        page = ctx.new_page()

        def on_request(req):
            u = req.url
            kind = stream_kind(req)
            if kind and u not in found:
                found[u] = request_info(req, kind)
                what = "stream" if kind == "hls" else "stream (video file)"
                print(f"  caught {what} #{len(found)}: {u[:100]}{'...' if len(u) > 100 else ''}")
            elif not kind and is_sub_url(u) and u not in subs:
                subs.append(u)

        ctx.on("request", on_request)
        if not args.show:  # in automatic mode, close ad pop-up tabs
            ctx.on("page", lambda pg: pg.close() if pg != page else None)

        print("Opening", args.page_url)
        try:
            page.goto(args.page_url, wait_until="domcontentloaded", timeout=45000)
        except Exception as e:
            print("  (page load warning:", e.__class__.__name__ + ")")

        if args.show:
            print("\n>> In the browser: click through the steps and ads until the REAL video plays.")
            print(">> Then close the browser window or press Enter here.\n")
        start = time.time()
        while not stop.is_set():
            try:
                if not args.show:
                    poke(page)
                    # automatic: stop after timeout, or 'settle' seconds after the last new stream
                    if time.time() - start > args.timeout:
                        break
                    if found and time.time() - max(v["t"] for v in found.values()) > args.settle:
                        break
                cookies = ctx.cookies()
                collect_durations(ctx, durs)
                (page if not page.is_closed() else ctx.pages[0]).wait_for_timeout(1000)
            except Exception:
                break  # user closed the window
            if args.show and not ctx.pages:
                break
        try:
            browser.close()
        except Exception:
            pass
    return found, cookies, subs, durs


def request_info(req, kind):
    try:
        headers = req.all_headers()
    except Exception:
        headers = req.headers
    return {"headers": headers, "frame": req.frame.url if req.frame else "", "t": time.time(), "kind": kind}


def cookie_header(cookies, url):
    host = url.split("/")[2].split(":")[0]
    pairs = [f"{c['name']}={c['value']}" for c in cookies
             if host.endswith(c["domain"].lstrip("."))]
    return "; ".join(pairs)


SKIP_HEADERS = {"host", "range", "accept-encoding", "content-length", "connection", "if-range",
                "if-none-match", "if-modified-since", "priority"}


def why_unreadable(found):
    """The reason the first unreadable stream gave, for the log."""
    return next((i["why"] for i in found.values() if i.get("why")), "")


def measure(url, info, cookies, durs=None):
    """Check a caught video. Returns {"kind", "dur", "height", "size", "headers"} or None if it
    can't be read. dur is 0 when a video file's length can't be found out."""
    # send what the browser sent (some servers check sec-fetch-*, accept, ...), minus what
    # depends on the single request or that urllib handles itself
    h = {k.lower(): v for k, v in info["headers"].items()
         if not k.startswith(":") and k.lower() not in SKIP_HEADERS}
    h.setdefault("referer", info["frame"])
    if "cookie" not in h:
        c = cookie_header(cookies, url)
        if c:
            h["cookie"] = c
    if info.get("kind") == "file":
        try:
            p = hd.probe_file(url, h, retries=2)
        except Exception as e:
            info["why"] = str(e) or e.__class__.__name__
            return None
        problem = hd.file_problem(p, allow_audio=False)
        if problem:
            info["why"] = problem
            return None
        dur = (durs or {}).get(url) or probe_duration(url, h)
        return {"kind": "file", "dur": dur, "height": 0, "size": p["size"] or 0, "headers": h}
    try:
        text = hd.fetch(url, h, retries=2).decode("utf-8", "replace")
    except Exception as e:
        info["why"] = str(e) or e.__class__.__name__
        return None
    if not text.lstrip().startswith("#EXTM3U"):
        info["why"] = "not an HLS playlist"
        return None
    height, media_url = 0, url
    if "#EXT-X-STREAM-INF" in text:  # master: measure via its first variant
        lines = text.splitlines()
        for i, line in enumerate(lines):
            if line.startswith("#EXT-X-STREAM-INF:"):
                res = hd.parse_attrs(line.split(":", 1)[1]).get("RESOLUTION", "")
                if "x" in res:
                    height = max(height, int(res.split("x")[1]))
                if media_url == url:
                    nxt = next((l.strip() for l in lines[i + 1:] if l.strip() and not l.startswith("#")), None)
                    if nxt:
                        media_url = hd.urljoin(url, nxt)
        try:
            text = hd.fetch(media_url, h, retries=2).decode("utf-8", "replace")
        except Exception:
            return None
    pieces = [l.strip() for l in text.splitlines() if l.strip() and not l.startswith("#")]
    if pieces and all(is_sub_url(p) for p in pieces):
        return None  # a subtitle playlist, not a video
    dur = 0.0
    for line in text.splitlines():
        if line.startswith("#EXTINF:"):
            try:
                dur += float(line[8:].split(",")[0])
            except ValueError:
                pass
    return {"kind": "hls", "dur": dur, "height": height, "size": 0, "headers": h}


def fmt(sec):
    sec = int(sec)
    return f"{sec // 3600}:{sec % 3600 // 60:02d}:{sec % 60:02d}"


def is_ad(c, min_length, min_size):
    return c["dur"] < min_length if c["dur"] else c["size"] < min_size


def pick_best(cands, min_length, min_size):
    """The real video among the caught ones (ads are short or small), or None.
    Videos of known length: the longest one over min_length. Video files whose length
    couldn't be measured: the biggest one over min_size."""
    timed = [c for c in cands if c["dur"] >= min_length]
    if timed:
        top = max(c["dur"] for c in timed)
        same = [c for c in timed if abs(c["dur"] - top) < 2]  # a master and its variant: same video
        return max(same, key=lambda c: (c["kind"] == "hls", c["height"], c["size"]))
    untimed = [c for c in cands if not c["dur"] and c["kind"] == "file" and c["size"] >= min_size]
    return max(untimed, key=lambda c: c["size"]) if untimed else None


def describe(c, min_length, min_size):
    length = fmt(c["dur"]) if c["dur"] else "?:??:??"
    if c["kind"] == "file":
        what = "file " + (hd.fmt_size(c["size"]) if c["size"] else "?")
    else:
        what = f"{c['height']}p max" if c["height"] else "single quality"
    return f"{length}  {what:>14}  {c['url'][:70]}" + ("  <- ad?" if is_ad(c, min_length, min_size) else "")


def main():
    ap = argparse.ArgumentParser(description="Find and download the real video on a page.")
    ap.add_argument("page_url")
    ap.add_argument("-o", "--output", default="video.mp4")
    ap.add_argument("--quality", default="best")
    ap.add_argument("--show", action="store_true", help="visible browser; you click through")
    ap.add_argument("--chrome", action="store_true", help="use installed Google Chrome")
    ap.add_argument("--match", help="only streams whose URL contains this text")
    ap.add_argument("--min-length", type=float, default=90, help="ignore streams shorter than this (s)")
    ap.add_argument("--min-size", type=float, default=20,
                    help="video files of unknown length: ignore ones smaller than this (MB)")
    ap.add_argument("--pick", action="store_true", help="choose the stream yourself")
    ap.add_argument("--timeout", type=int, default=120, help="automatic mode: max seconds")
    ap.add_argument("--settle", type=int, default=25,
                    help="automatic mode: stop this many seconds after the last new stream")
    ap.add_argument("--print-only", action="store_true")
    ap.add_argument("--threads", type=int, default=8, help="connections for the download")
    ap.add_argument("--limit", type=float, default=0, help="speed limit in Mbps (0 = none)")
    ap.add_argument("--control", help="file with {\"limit_mbps\": X} to change the limit live")
    ap.add_argument("--events", action="store_true", help="machine-readable progress (for the app)")
    hd.add_sub_args(ap)
    a = ap.parse_args()

    found, cookies, subs, durs = capture(a)
    if a.match:
        found = {u: v for u, v in found.items() if a.match.lower() in u.lower()}
    if not found:
        fail("no video stream was seen on the page. Use --show and let the real video start "
             "playing before you close the window.", 7)

    print("\nChecking streams...")
    min_size = a.min_size * hd.MB
    cands = []
    for u, info in found.items():
        m = measure(u, info, cookies, durs)
        if m is None:
            print(f"  [unreadable] {u[:80]}\n      reason: {info.get('why') or 'unknown'}")
            continue
        m["url"] = u
        cands.append(m)
    if not cands:
        fail("streams were seen but none could be read (link expired, or the server blocks "
             "downloads outside the browser).", 2)
    cands.sort(key=lambda c: (c["dur"], c["size"], c["height"]), reverse=True)
    for i, c in enumerate(cands, 1):
        print(f"  {i}. {describe(c, a.min_length, min_size)}")

    if a.pick:
        n = input("Which one? [1] ").strip() or "1"
        chosen = cands[int(n) - 1]
    else:
        chosen = pick_best(cands, a.min_length, min_size)
        if not chosen:
            fail(f"only short streams found (under {a.min_length:.0f}s, or video files under "
                 f"{a.min_size:g} MB) - probably just ads. Use --show and let the real video start, "
                 "or lower --min-length / --min-size.", 7)
    print(f"\nChosen: {describe(chosen, a.min_length, min_size).split('  <-')[0].strip()}"
          + ("  (direct video file)" if chosen["kind"] == "file" else ""))
    print(f"  {chosen['url']}")

    h = chosen["headers"]
    if a.print_only:
        for k, v in h.items():
            print(f"{k}: {v}")
        return
    cmd = [sys.executable, os.path.join(HERE, "hls_download.py"), chosen["url"],
           "-o", a.output, "--quality", a.quality, "--threads", str(a.threads), "--limit", str(a.limit)]
    if a.control:
        cmd += ["--control", a.control]
    if a.events:
        cmd.append("--events")
    if chosen["kind"] == "file":
        cmd.append("--direct")
    cmd += hd.sub_cli_flags(a)
    if not a.no_subs:
        for s in subs:
            cmd += ["--sub", s]
    cmd += hd.header_flags(h)
    print()
    rc = subprocess.call(cmd)
    if rc == 3:  # some pieces failed: one more go, resuming from the saved pieces
        print("Retrying the missing pieces...")
        time.sleep(5)
        rc = subprocess.call(cmd)
    sys.exit(rc)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\nERROR: cancelled")
        sys.exit(130)
