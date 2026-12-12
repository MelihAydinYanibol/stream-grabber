#!/usr/bin/env python3
"""
bulk_grab.py - record your clicks on one video page, then repeat them on a list
of pages and download the real video from each.

Needs stream_grab.py and hls_download.py in the same folder.
Setup (once):  pip install playwright cryptography
               python -m playwright install chromium

1) RECORD (once) - a browser window opens; do what you normally do:
     python bulk_grab.py record "https://first-page" steps.json
   Click through the steps / ads until the real video plays, then close the
   window or press Enter in the terminal. Your clicks are saved to steps.json.

2) RUN on many links - put one link per line in links.txt. Alternatives for the
   same video go on the same line, separated by |  - they're tried in order if the
   one before fails:
     https://site-a/ep1 | https://site-b/ep1 | https://site-c/ep1
   then:
     python bulk_grab.py run links.txt steps.json -o downloads --quality 720
   Options:
     --show            watch it work (recommended for the first run)
     --chrome          use your installed Google Chrome
     --match vidmoly   only consider streams whose URL contains this text
     --min-length 90   ignore streams shorter than this many seconds (ads)
     --min-size 20     video files whose length is unknown: ignore ones under this many MB
     --step-wait 15    max seconds to wait for each button to appear
     --speed 1.0       2.0 = wait half as long between clicks as you did

     --retries 2       extra tries per link; each one reopens the page for a fresh link
     --pages 2         pages opened at the same time to find the video streams
     --parallel 2      videos downloading at the same time
     --threads 8       connections per video
     --limit 50        total speed limit in Mbps for the whole run (0 = no limit)
     --redownload      also download links that were already downloaded before
     --no-polite       turn off polite mode (on by default; see below)
     --pause 8-25      polite mode: random pause between pages on the same site

Polite mode (on by default) keeps the run gentle on the site: one page and one
video at a time, at most 4 connections and 30 Mbps, one retry round, a pause
between pages on the same site, and a 10-minute pause if the site refuses pages
or several fail in a row (the run stops if that keeps happening). It only lowers
your settings. Use --no-polite to run exactly as configured.
     --no-subs         don't save subtitles (saved by default when there are any)
     --sub-langs en,tr only these subtitle languages; --sub-format vtt for .vtt files

Links already downloaded (listed in downloads/done.json) are skipped, so you can
safely run the same list again. Failed links go to downloads/failed.txt with the
reason; that file can be used as the links file for another run.
steps.json is plain text; you can edit delays or delete wrong clicks in it.
"""
import argparse
import collections
import json
import os
import queue
import random
import re
import sys
import threading
import time
from urllib.parse import urlparse

from playwright.sync_api import sync_playwright

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import stream_grab as sg  # noqa: E402
import hls_download as hd  # noqa: E402

# Injected into every page and iframe while recording: reports each click.
RECORDER_JS = r"""
(() => {
  if (window.__recInstalled) return; window.__recInstalled = true;
  function sel(el) {
    if (!(el instanceof Element)) return null;
    const parts = [];
    while (el && el.nodeType === 1 && parts.length < 5) {
      let s = el.tagName.toLowerCase();
      if (el.id && !/\d{3,}|[0-9a-f]{8,}/i.test(el.id)) { parts.unshift(s + '#' + CSS.escape(el.id)); break; }
      const cls = [...el.classList].filter(c => !/\d{3,}|active|hover|focus|show|open|hidden/i.test(c)).slice(0, 3);
      if (cls.length) s += '.' + cls.map(c => CSS.escape(c)).join('.');
      const p = el.parentElement;
      if (p) {
        const same = [...p.children].filter(c => c.tagName === el.tagName);
        if (same.length > 1) s += ':nth-of-type(' + (same.indexOf(el) + 1) + ')';
      }
      parts.unshift(s);
      if (el.tagName === 'BODY') break;
      el = p;
    }
    return parts.join(' > ');
  }
  document.addEventListener('click', e => {
    if (!e.isTrusted) return;
    const t = e.target.closest('button,a,[role=button],[onclick],input,li,span,div') || e.target;
    const r = t.getBoundingClientRect();
    try {
      window.__recClick({
        selector: sel(t),
        text: (t.innerText || t.value || t.getAttribute('aria-label') || '').trim().slice(0, 60),
        tag: t.tagName.toLowerCase(),
        x: e.clientX, y: e.clientY,
        rx: r.width ? (e.clientX - r.left) / r.width : 0.5,
        ry: r.height ? (e.clientY - r.top) / r.height : 0.5,
        vw: window.innerWidth, vh: window.innerHeight
      });
    } catch (err) {}
  }, true);
})();
"""


def frame_key(url):
    """host + path, without query/hash or ids that change per video."""
    u = urlparse(url)
    path = re.sub(r"/[A-Za-z0-9_-]{6,}(?=/|$|\.)", "/*", u.path)
    return {"host": u.netloc, "path": path, "is_top": False}


# ---------------------------------------------------------------- record
def record(url, out_path, chrome=False, driver=None):
    steps, last = [], [time.time()]
    stop = threading.Event()

    with sync_playwright() as p:
        launch = {"headless": driver is not None}
        if chrome:
            launch["channel"] = "chrome"
        browser = sg.launch_browser(p, launch)
        ctx = browser.new_context(viewport={"width": 1280, "height": 720})
        pages = []
        ctx.on("page", lambda pg: pages.append(pg))

        def on_click(source, info):
            now = time.time()
            fr = source["frame"]
            pg = source["page"]
            info["delay"] = round(now - last[0], 1)
            last[0] = now
            info["page_index"] = pages.index(pg) if pg in pages else 0
            info["frame"] = frame_key(fr.url)
            info["frame"]["is_top"] = fr == pg.main_frame
            steps.append(info)
            where = "page" if info["frame"]["is_top"] else "frame " + info["frame"]["host"]
            label = info["text"] or info["selector"]
            print(f"  step {len(steps)}: click '{label[:40]}' in {where} (after {info['delay']}s)")

        ctx.expose_binding("__recClick", on_click)
        ctx.add_init_script(RECORDER_JS)
        page = ctx.new_page()
        print("Opening", url)
        page.goto(url, wait_until="domcontentloaded", timeout=60000)
        last[0] = time.time()

        if driver:  # automated test hook
            driver(page)
        else:
            print("\n>> Do your clicks until the REAL video plays, then close the window or press Enter.\n")

            def wait_enter():
                try:
                    input()
                except EOFError:
                    return
                stop.set()
            threading.Thread(target=wait_enter, daemon=True).start()
            while not stop.is_set():
                try:
                    if not any(not pg.is_closed() for pg in ctx.pages):
                        break
                    next(pg for pg in ctx.pages if not pg.is_closed()).wait_for_timeout(500)
                except Exception:
                    break
        try:
            browser.close()
        except Exception:
            pass

    with open(out_path, "w", encoding="utf-8") as f:
        json.dump({"recorded_on": url, "steps": steps}, f, indent=2, ensure_ascii=False)
    print(f"\nSaved {len(steps)} steps to {out_path}")


# ---------------------------------------------------------------- replay
def find_frames(page, step):
    """Frames that match where the click was recorded, best first."""
    fk = step["frame"]
    if fk["is_top"]:
        return [page.main_frame]
    exact, host_only = [], []
    for fr in page.frames:
        k = frame_key(fr.url)
        if k["host"] == fk["host"]:
            (exact if k["path"] == fk["path"] else host_only).append(fr)
    return exact + host_only


def click_step(ctx, main_page, step, wait_s):
    deadline = time.time() + wait_s
    while time.time() < deadline:
        live = [pg for pg in ctx.pages if not pg.is_closed()]
        idx = step.get("page_index", 0)
        candidates = ([live[idx]] if idx < len(live) else []) + [pg for pg in live if pg is not main_page]
        if main_page not in candidates:
            candidates.append(main_page)
        for pg in candidates:
            for fr in find_frames(pg, step):
                # 1) the recorded CSS selector
                try:
                    loc = fr.locator(step["selector"]).first
                    if loc.count() and loc.is_visible():
                        loc.click(timeout=2000, position=_pos(loc, step))
                        return "selector"
                except Exception:
                    pass
                # 2) same tag with the same visible text
                if step.get("text") and len(step["text"]) < 40:
                    try:
                        loc = fr.locator(f"{step['tag']}:visible", has_text=step["text"]).first
                        if loc.count():
                            loc.click(timeout=2000)
                            return "text"
                    except Exception:
                        pass
        main_page.wait_for_timeout(500)
    # 3) last resort: click the same screen position inside the same frame
    try:
        for fr in find_frames(main_page, step):
            off_x = off_y = 0
            if fr != main_page.main_frame:
                box = fr.frame_element().bounding_box()
                if not box:
                    continue
                off_x, off_y = box["x"], box["y"]
            main_page.mouse.click(off_x + step["x"], off_y + step["y"])
            return "position"
    except Exception:
        pass
    return None


def _pos(loc, step):
    try:
        box = loc.bounding_box()
        if box and box["width"] > 2 and box["height"] > 2:
            return {"x": box["width"] * min(max(step.get("rx", .5), .05), .95),
                    "y": box["height"] * min(max(step.get("ry", .5), .05), .95)}
    except Exception:
        pass
    return None


def run_one(p, url, steps, a, say=print):
    """Open the page, repeat the recorded clicks, collect every stream requested."""
    found, subs, durs = {}, [], {}
    launch = {"headless": not a.show}
    if a.chrome:
        launch["channel"] = "chrome"
    try:
        browser = sg.launch_browser(p, launch)
    except SystemExit:
        raise Fatal("the browser could not start (see the error above)")
    ctx = browser.new_context(viewport={"width": 1280, "height": 720})
    page = ctx.new_page()
    notes = []

    def on_request(req):
        u = req.url
        kind = sg.stream_kind(req)
        if kind and u not in found:
            found[u] = sg.request_info(req, kind)
            say(f"stream seen{' (video file)' if kind == 'file' else ''}: {u[:90]}")
        elif not kind and sg.is_sub_url(u) and u not in subs:
            subs.append(u)
    ctx.on("request", on_request)

    title, cookies = "", []
    try:
        for attempt in range(3):
            try:
                resp = page.goto(url, wait_until="domcontentloaded", timeout=45000)
                if resp is not None and resp.status >= 400:
                    notes.append(f"page returned HTTP {resp.status}")
                    if resp.status in (404, 410):
                        raise PageGone(f"page not found (HTTP {resp.status})")
                    if resp.status in PUSHBACK_STATUSES:
                        raise SitePushback(f"the site refused the page (HTTP {resp.status})")
                break
            except (PageGone, SitePushback):
                raise
            except Exception as e:
                if attempt == 2:
                    raise RuntimeError("page did not load: " + str(e).splitlines()[0][:120])
                say(f"page load problem, retrying ({str(e).splitlines()[0][:80]})")
                page.wait_for_timeout(3000)
        try:
            title = page.title()
        except Exception:
            pass
        missing = 0
        for i, st in enumerate(steps, 1):
            page.wait_for_timeout(int(min(st.get("delay", 1), 60) / a.speed * 1000))
            try:
                how = click_step(ctx, page, st, a.step_wait)
            except Exception as e:
                how = None
                say(f"(click error: {str(e).splitlines()[0][:80]})")
            label = (st.get("text") or st["selector"])[:35]
            say(f"step {i}/{len(steps)} '{label}': {how or 'NOT FOUND - skipped'}")
            missing += how is None
        if missing:
            notes.append(f"{missing} of {len(steps)} clicks not found")
        start = time.time()
        while time.time() - start < a.timeout:
            try:
                sg.poke(page)
                sg.collect_durations(ctx, durs)
                page.wait_for_timeout(1500)
            except Exception:
                break
            if found and time.time() - max(v["t"] for v in found.values()) > a.settle:
                break
        try:
            cookies = ctx.cookies()
        except Exception:
            pass
    finally:
        try:
            browser.close()
        except Exception:
            pass
    return found, cookies, title, notes, subs, durs


def choose(found, cookies, a, durs=None):
    if a.match:
        found = {u: v for u, v in found.items() if a.match.lower() in u.lower()}
    cands = []
    for u, info in found.items():
        m = sg.measure(u, info, cookies, durs)
        if m:
            m["url"] = u
            cands.append(m)
    return sg.pick_best(cands, a.min_length, a.min_size * hd.MB), len(found), len(cands)


def safe_name(s, fallback):
    s = re.sub(r"[^\w\s.-]", "", s, flags=re.UNICODE).strip(" .")
    s = re.sub(r"\s+", " ", s)[:80]
    return s or fallback


class Fatal(Exception):
    pass


class PageGone(Exception):
    pass


class SitePushback(Exception):
    """The site answered a page visit with 'too many requests' / 'forbidden'."""


# ------------------------------------------------------------------ polite mode
POLITE_CAPS = {"pages": 1, "parallel": 1, "threads": 4, "retries": 1}
POLITE_LIMIT_MBPS = 30
PUSHBACK_STATUSES = (403, 429, 503)


def apply_polite(a):
    """Polite mode: lower the settings to gentle values (never raises them).
    Returns a list of what was changed, for the log."""
    if not getattr(a, "polite", False):
        return []
    changes = []
    for key, cap in POLITE_CAPS.items():
        if getattr(a, key) > cap:
            changes.append(f"{key} {getattr(a, key)} -> {cap}")
            setattr(a, key, cap)
    if not a.limit or a.limit > POLITE_LIMIT_MBPS:
        changes.append(f"speed limit {f'{a.limit:g} Mbps' if a.limit else 'none'} -> {POLITE_LIMIT_MBPS} Mbps")
        a.limit = POLITE_LIMIT_MBPS
    return changes


def parse_pause(text):
    """'8-25' -> (8.0, 25.0); '10' -> (10.0, 10.0)."""
    try:
        parts = [float(x) for x in str(text).replace(" ", "").split("-", 1)]
    except ValueError:
        raise argparse.ArgumentTypeError("use seconds like 8-25 or 10")
    lo, hi = (parts[0], parts[-1])
    if lo < 0 or hi < lo or hi > 3600:
        raise argparse.ArgumentTypeError("use seconds like 8-25 (between 0 and 3600, low before high)")
    return lo, hi


class Pacer:
    """Spaces out visits to the same site and backs off when the site pushes back.

    After each page visit the next visit to that site waits a random pause from
    `pause`. If the site refuses a page (403/429/503) or `fail_streak` visits in a
    row fail, all visits to it wait `cooldown` seconds; if that keeps happening
    (more than `max_cooldowns` times) the run should stop.
    """

    def __init__(self, pause=(0, 0), cooldown=600, fail_streak=3, max_cooldowns=2, backoff=True,
                 now=time.monotonic, rand=random.uniform):
        self.pause, self.cooldown = pause, cooldown
        self.fail_streak, self.max_cooldowns, self.backoff = fail_streak, max_cooldowns, backoff
        self._now, self._rand = now, rand
        self._lock = threading.Lock()
        self._next = {}       # host -> earliest time of the next visit
        self._streak = {}     # host -> failed visits in a row
        self._cooldowns = {}  # host -> how many cool-downs so far

    @staticmethod
    def host(url):
        h = urlparse(url).netloc.lower()
        return h[4:] if h.startswith("www.") else h

    def wait_needed(self, host):
        with self._lock:
            return max(0.0, self._next.get(host, 0.0) - self._now())

    def wait_turn(self, host, stop):
        """Block until a visit to `host` is allowed. Returns False if `stop` was set."""
        while True:
            w = self.wait_needed(host)
            if w <= 0:
                return True
            if stop.wait(min(w, 1.0)):
                return False

    def visit_done(self, host, ok, pushback=False):
        """Record a visit's outcome. Returns None, ('cooldown', seconds) or ('stop', None)."""
        with self._lock:
            now = self._now()
            lo, hi = self.pause
            gap = self._rand(lo, hi) if hi > 0 else 0.0
            if ok:
                self._streak[host] = 0
                self._next[host] = now + gap
                return None
            self._streak[host] = self._streak.get(host, 0) + 1
            if self.backoff and (pushback or self._streak[host] >= self.fail_streak):
                self._streak[host] = 0
                self._cooldowns[host] = self._cooldowns.get(host, 0) + 1
                if self._cooldowns[host] > self.max_cooldowns:
                    return ("stop", None)
                self._next[host] = now + self.cooldown
                return ("cooldown", self.cooldown)
            self._next[host] = now + gap
            return None


def parse_line(line):
    """'main | alt1 | alt2  # comment' -> ['main', 'alt1', 'alt2'] (only http links kept)."""
    line = line.split(" #")[0].strip()
    out = []
    for part in line.split("|"):
        part = part.strip()
        if part.startswith(("http://", "https://")) and part not in out:
            out.append(part)
    return out


def read_links(path):
    """List of source lists; the first link of each line identifies it."""
    rows, seen = [], set()
    with open(path, encoding="utf-8") as f:
        for line in f:
            srcs = parse_line(line)
            if srcs and srcs[0] not in seen:
                seen.add(srcs[0])
                rows.append(srcs)
    return rows


class Link:
    def __init__(self, n, sources):
        self.n = n
        self.key = sources[0]             # identity: used for done.json / skipping
        self.sources = list(sources)      # main link first, then alternatives (dead ones removed)
        self.original = list(sources)
        self.src = 0                      # which source is being tried
        self.reasons = {}                 # source -> last error
        self.attempt = 0                  # finished rounds over all sources
        self.base_name = None
        self.cand = None
        self.subs = []
        self.done = 0
        self.total = 0
        self.start_done = None            # pieces already saved when this download started
        self.refreshes = 0                # fresh links fetched after one expired mid-download
        self.stale_refreshes = 0          # ... in a row without any progress
        self.host = None                  # site of the found video (set when it's found)

    @property
    def url(self):
        return self.sources[self.src]

    @property
    def line(self):
        return " | ".join(self.original)

    def src_label(self):
        i = self.original.index(self.url)
        return "main link" if i == 0 else f"alternative {i}"


def load_site_steps(folder):
    """All recorded steps in a folder, keyed by the site they were recorded on."""
    by_host = {}
    if not folder or not os.path.isdir(folder):
        return by_host
    for f in sorted(os.listdir(folder)):
        if f.endswith(".json"):
            try:
                with open(os.path.join(folder, f), encoding="utf-8") as fh:
                    d = json.load(fh)
                host = urlparse(d.get("recorded_on", "")).netloc.lower()
                if host and d.get("steps") is not None:
                    by_host.setdefault(host, (f[:-5], d["steps"]))
            except Exception:
                pass
    return by_host


def pick_steps(url, main, by_host):
    """Steps recorded on this link's site if there are any, else the chosen ones."""
    host = urlparse(url).netloc.lower()
    bare = host[4:] if host.startswith("www.") else host
    for h, val in by_host.items():
        hb = h[4:] if h.startswith("www.") else h
        if hb == bare or bare.endswith("." + hb) or hb.endswith("." + bare):
            return val
    return main


def run(a):
    emit, event = hd.emit, hd.event
    try:
        with open(a.steps, encoding="utf-8") as f:
            main_steps = (os.path.basename(a.steps)[:-5], json.load(f)["steps"])
    except Exception as e:
        sg.fail(f"can't read the steps file {a.steps}: {e}", 1)
    site_steps = load_site_steps(a.steps_dir) if a.steps_dir else {}
    try:
        urls = read_links(a.links)
    except OSError as e:
        sg.fail(f"can't read the links file: {e}", 1)
    if not urls:
        sg.fail("no links found (each line must start with http)", 1)
    try:
        os.makedirs(a.out_dir, exist_ok=True)
    except OSError as e:
        sg.fail(f"can't create the download folder: {e}", 5)

    N = len(urls)
    polite_changes = apply_polite(a)
    pacer = Pacer(pause=a.pause if a.polite else (0, 0), cooldown=a.cooldown, backoff=a.polite)
    pages_at_once = max(1, a.pages)
    videos_at_once = max(1, a.parallel)
    bw = hd.Bandwidth(hd.Bandwidth.mbps_to_bytes(a.limit))
    stop = threading.Event()          # set on fatal error / cancel
    lock = threading.Lock()
    capture_q, download_q = queue.Queue(), queue.Queue()
    # Links that are being opened, waiting, or downloading. Capped so captured links
    # don't sit in the queue long enough to expire.
    inflight = threading.Semaphore(videos_at_once + pages_at_once)
    active = {}                       # n -> Link currently downloading
    # Sites whose video links stopped working during a download (they expire fast, or opening the
    # next video cancels the previous link): their pages are opened only when that site has no
    # download running or waiting, so a link is used right after it is made.
    expiring = set()
    busy = collections.Counter()      # host -> links found and not yet done downloading
    refreshing = {}                   # link number -> host, waiting for a fresh link (they go first)
    counts = {"ok": 0, "skipped": 0, "failed": 0}
    finished = [0]
    report, fatal = [], []

    done_path = os.path.join(a.out_dir, "done.json")
    try:
        with open(done_path, encoding="utf-8") as f:
            done_map = json.load(f)
    except Exception:
        done_map = {}

    def say(link, msg):
        emit(f"[{link.n}/{N}] {msg}")

    def status(link, st, detail=""):
        event(ev="link", n=link.n, url=link.key, line=link.line, src=link.original.index(link.url) + 1,
              nsrc=len(link.original), cur=link.url, status=st, detail=detail)

    def save():
        try:
            with open(done_path, "w", encoding="utf-8") as f:
                json.dump(done_map, f, indent=1, ensure_ascii=False)
            with open(os.path.join(a.out_dir, "report.json"), "w", encoding="utf-8") as f:
                json.dump(sorted(report, key=lambda r: r["n"]), f, indent=1, ensure_ascii=False)
            failed = sorted((r for r in report if r["status"] == "failed"), key=lambda r: r["n"])
            fp = os.path.join(a.out_dir, "failed.txt")
            if failed:
                with open(fp, "w", encoding="utf-8") as f:
                    f.write("".join(f"{r['line']}  # {r['detail']}\n" for r in failed))
            elif os.path.exists(fp):
                os.remove(fp)
        except OSError as e:
            emit(f"(couldn't save progress files: {e})")

    def finish(link, st, detail):
        with lock:
            counts[st] += 1
            finished[0] += 1
            report.append({"n": link.n, "url": link.key, "line": link.line, "status": st,
                           "detail": detail, "source": link.url})
            if st == "ok":
                done_map[link.key] = detail
            save()
        shown = os.path.basename(detail) if st in ("ok", "skipped") else detail
        say(link, f"RESULT {st}: " + (f"already downloaded ({shown})" if st == "skipped" else shown))
        status(link, st, shown)

    def give_up(link, reason):
        if len(link.reasons) > 1:
            reason = f"all {len(link.reasons)} sources failed - " + "; ".join(
                f"{'main' if u == link.key else 'alt ' + str(link.original.index(u))}: {r}"
                for u, r in link.reasons.items())
        finish(link, "failed", reason)

    def failed_try(link, reason, retryable=True):
        """Move on to the next alternative; after all sources were tried, start another
        round (fresh page visits) after a pause, or give up.
        retryable=False: this source is dead (page gone, DRM) - drop it."""
        link.reasons[link.url] = reason
        with lock:
            refreshing.pop(link.n, None)
        if stop.is_set():
            return finish(link, "failed", reason)
        if not retryable:
            if len(link.sources) == 1:
                return give_up(link, reason)
            dead = link.sources.pop(link.src)
            say(link, f"dropping {dead[:70]} ({reason})")
            if link.src >= len(link.sources):
                link.src = 0
                link.attempt += 1
            nxt_wait = 0
        elif len(link.sources) > 1 and link.src + 1 < len(link.sources):
            link.src += 1                      # try the next alternative right away
            nxt_wait = 2
        else:
            link.src = 0                       # every source tried: new round
            link.attempt += 1
            nxt_wait = min(10 * link.attempt, 60)
        if link.attempt > a.retries:
            return give_up(link, reason)
        where = link.src_label()
        say(link, f"RETRY: {reason} -> trying {where} ({link.url[:70]})"
            + (f" in {nxt_wait}s" if nxt_wait else ""))
        status(link, "retrying", f"{reason} - next: {where}")
        t = threading.Timer(nxt_wait, capture_q.put, [link])
        t.daemon = True
        t.start()

    def wait_for_site(link, host):
        """For a site whose links expire: wait until none of its videos is downloading or
        waiting, and let links that need a fresh link go first. False: put back / stopped."""
        said = False
        while not stop.is_set():
            with lock:
                first = [n for n, h in refreshing.items() if h == host]
                if not busy[host] and (not first or link.n in first):
                    return True
                other_first = first and link.n not in first and not busy[host]
            if other_first:                    # a half-done video needs a fresh link first
                time.sleep(0.5)
                capture_q.put(link)
                return False
            if not said:
                status(link, "waiting", "for the current download (this site's links expire)")
                said = True
            time.sleep(0.5)
        failed_try(link, "stopped")
        return False

    def expired(e):
        return isinstance(e, hd.DLError) and any(s in str(e) for s in ("401", "403", "expired"))

    def refresh(link, reason):
        """The video link stopped working mid-download: open the page again for a fresh one and
        go on from the saved pieces. Not a failed try while the download keeps making progress."""
        progressed = link.start_done is not None and link.done > link.start_done
        link.stale_refreshes = 0 if progressed else link.stale_refreshes + 1
        if link.stale_refreshes > 2 or link.refreshes >= 60:
            return False
        link.refreshes += 1
        with lock:
            expiring.add(link.host)
            refreshing[link.n] = link.host
        have = f"{link.done}/{link.total} pieces saved, " if link.total else ""
        say(link, f"the video link expired ({reason.split(' (')[0]}); {have}getting a fresh one from the page")
        status(link, "retrying", "link expired - getting a fresh one")
        capture_q.put(link)
        return True

    def all_done():
        with lock:
            return finished[0] >= N

    def capture_worker():
        try:
            with sync_playwright() as p:
                while not stop.is_set() and not all_done():
                    try:
                        link = capture_q.get(timeout=0.5)
                    except queue.Empty:
                        continue
                    while not inflight.acquire(timeout=0.5):
                        if stop.is_set():
                            return
                    handed_over = False
                    try:
                        host = pacer.host(link.url)
                        if host in expiring and not wait_for_site(link, host):
                            continue
                        wait = pacer.wait_needed(host)
                        if wait >= 1:
                            status(link, "waiting", f"pause {wait:.0f}s before opening (polite mode)")
                            say(link, f"waiting {wait:.0f}s before opening the next page on {host}")
                        if not pacer.wait_turn(host, stop):
                            failed_try(link, "stopped")
                            continue

                        def visited(ok, pushback=False, why=""):
                            r = pacer.visit_done(host, ok, pushback)
                            if r and r[0] == "cooldown":
                                emit(f"Polite mode: {host} seems to be limiting you ({why}); "
                                     f"pausing visits to it for {r[1] // 60:g} minutes")
                            elif r and r[0] == "stop":
                                fatal.append(f"{host} kept refusing or failing ({why}). Stopped so you "
                                             "don't get blocked; try again later.")
                                stop.set()

                        sname, steps = pick_steps(link.url, main_steps, site_steps)
                        extra = f", {link.src_label()}" if len(link.sources) > 1 else ""
                        status(link, "opening", f"finding the video (round {link.attempt + 1}{extra})")
                        say(link, f"opening {link.url}" + (f"  [steps: {sname}]" if site_steps else ""))
                        try:
                            found, cookies, title, notes, subs, durs = run_one(p, link.url, steps, a,
                                                                               lambda m: say(link, m))
                        except PageGone as e:
                            visited(True)                  # the site answered; the link is just dead
                            failed_try(link, str(e), retryable=False)
                            continue
                        except SitePushback as e:
                            visited(False, pushback=True, why=str(e))
                            failed_try(link, str(e))
                            continue
                        except Fatal:
                            raise
                        except Exception as e:
                            reason = str(e).splitlines()[0][:160] or e.__class__.__name__
                            visited(False, why=reason)
                            failed_try(link, reason)
                            continue
                        c, seen, readable = choose(found, cookies, a, durs)
                        if not c:
                            if not seen:
                                reason = "no video stream appeared" + (f" ({'; '.join(notes)})" if notes else "")
                            elif not readable:
                                why = sg.why_unreadable(found)
                                reason = (f"{seen} streams seen but none could be read"
                                          + (f": {why}" if why else " (blocked or expired)"))
                            else:
                                reason = (f"only short streams (ads?) found; none over {a.min_length:.0f}s"
                                          f" (or {a.min_size:g} MB for video files)")
                            visited(False, why=reason)
                            failed_try(link, reason)
                            continue
                        visited(True)
                        if link.base_name is None:  # same name on retries -> downloads resume
                            link.base_name = f"{link.n:03d} - {safe_name(title, f'video_{link.n:03d}')}"
                        link.cand = c
                        link.subs = subs
                        what = (sg.fmt(c["dur"]) if c["dur"] else hd.fmt_size(c["size"])) + \
                            (" video file" if c["kind"] == "file" else " video")
                        say(link, f"found {what}, waiting for a download slot")
                        status(link, "waiting", f"{what} found")
                        with lock:
                            busy[host] += 1
                            refreshing.pop(link.n, None)
                        link.host = host
                        download_q.put(link)
                        handed_over = True
                    finally:
                        if not handed_over:
                            inflight.release()
        except Fatal as e:
            fatal.append(str(e))
            stop.set()
        except Exception as e:
            fatal.append("browser worker crashed: " + str(e).splitlines()[0][:150])
            stop.set()

    def download_worker():
        while not stop.is_set() and not all_done():
            try:
                link = download_q.get(timeout=0.5)
            except queue.Empty:
                continue
            try:
                c = link.cand
                out = os.path.join(a.out_dir, link.base_name + ".mp4")
                h = c["headers"]
                headers = hd.browser_headers(h)
                status(link, "downloading", os.path.basename(out))
                say(link, f"downloading -> {os.path.basename(out)}")
                with lock:
                    active[link.n] = link
                link.done, link.total, link.start_done = 0, 0, None

                def prog(d, t, link=link):
                    if link.start_done is None:
                        link.start_done = d
                    link.done, link.total = d, t
                try:
                    saved = hd.download_any(c["url"], out, headers, c["kind"], quality=a.quality,
                                            threads=a.threads, retries=6, bw=bw,
                                            log=lambda m, link=link: say(link, m), progress=prog, cancel=stop,
                                            page_subs=link.subs, **hd.sub_kwargs(a))
                    finish(link, "ok", saved)
                except hd.Cancelled:
                    pass
                except hd.UnsupportedError as e:      # DRM on this source: try the others
                    failed_try(link, str(e), retryable=False)
                except hd.OutputError as e:
                    fatal.append(str(e))
                    finish(link, "failed", str(e))
                    stop.set()
                except hd.DLError as e:          # expired link / missing pieces -> fresh page
                    if not (expired(e) and refresh(link, str(e))):
                        failed_try(link, str(e))
                except Exception as e:
                    failed_try(link, f"{e.__class__.__name__}: {e}")
            finally:
                with lock:
                    active.pop(link.n, None)
                    busy[link.host] -= 1
                inflight.release()

    # queue everything, skipping what's already downloaded
    links = [Link(n, srcs) for n, srcs in enumerate(urls, 1)]
    alts = sum(1 for l in links if len(l.sources) > 1)
    event(ev="start", total=N, pages=pages_at_once, parallel=videos_at_once,
          threads=a.threads, limit=round(bw.limit))
    if a.polite:
        emit(f"Polite mode: one page and one video at a time, {a.threads} connections, "
             f"{a.limit:g} Mbps, {a.pause[0]:g}-{a.pause[1]:g}s pause between pages on the same site, "
             f"{a.cooldown // 60:g}-minute pause if the site pushes back"
             + (f" (lowered: {', '.join(polite_changes)})" if polite_changes else ""))
    emit(f"{N} links | pages at once: {pages_at_once} | videos at once: {videos_at_once} | "
         f"connections per video: {a.threads} | speed limit: "
         + (f"{a.limit:g} Mbps" if a.limit else "none")
         + (f" | {alts} with alternatives" if alts else "")
         + (f" | steps picked per site from {len(site_steps)} recordings" if site_steps else ""))
    for link in links:
        prev = done_map.get(link.key)
        if prev and os.path.exists(prev) and not a.redownload:
            finish(link, "skipped", prev)
        else:
            status(link, "queued")
            capture_q.put(link)

    workers = [threading.Thread(target=capture_worker, daemon=True) for _ in range(pages_at_once)]
    workers += [threading.Thread(target=download_worker, daemon=True) for _ in range(videos_at_once)]
    for w in workers:
        w.start()

    cancelled = False
    try:
        while not all_done() and not stop.is_set():
            time.sleep(1)
            if a.control:
                c = hd.read_control(a.control)
                if c and "limit_mbps" in c and abs(hd.Bandwidth.mbps_to_bytes(c["limit_mbps"]) - bw.limit) > 1:
                    bw.set_limit_mbps(c["limit_mbps"])
                    emit("Speed limit changed to " + (f"{c['limit_mbps']:g} Mbps" if c["limit_mbps"] else "no limit"))
            event(ev="rate", bps=round(bw.rate()), total=bw.total, limit=round(bw.limit))
            with lock:
                for link in active.values():
                    if link.total:
                        event(ev="prog", n=link.n, done=link.done, total=link.total)
            if not any(w.is_alive() for w in workers):
                break
    except KeyboardInterrupt:
        cancelled = True
        stop.set()
    stop.set()
    for w in workers:
        w.join(timeout=15)
    event(ev="rate", bps=0, total=bw.total, limit=round(bw.limit))
    save()

    left = N - finished[0]
    emit(f"\nFinished: {counts['ok']} downloaded, {counts['skipped']} skipped, {counts['failed']} failed"
         + (f", {left} not done" if left else "")
         + (f" (see {os.path.join(a.out_dir, 'failed.txt')})" if counts["failed"] else ""))
    emit(f"Data downloaded: {bw.total / 1e6:.1f} MB")
    if cancelled or fatal:
        emit("ERROR: stopped early: " + ("cancelled" if cancelled else fatal[0]))
        sys.exit(130 if cancelled else 1)
    sys.exit(1 if counts["failed"] and not counts["ok"] and not counts["skipped"] else 0)


def main():
    ap = argparse.ArgumentParser(description="Record clicks once, replay them on many pages.")
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("record")
    r.add_argument("url")
    r.add_argument("steps")
    r.add_argument("--chrome", action="store_true")
    u = sub.add_parser("run")
    u.add_argument("links")
    u.add_argument("steps")
    u.add_argument("-o", "--out-dir", default="downloads")
    u.add_argument("--quality", default="best")
    u.add_argument("--show", action="store_true")
    u.add_argument("--chrome", action="store_true")
    u.add_argument("--match")
    u.add_argument("--min-length", type=float, default=90)
    u.add_argument("--min-size", type=float, default=20,
                   help="video files of unknown length: ignore ones smaller than this (MB)")
    u.add_argument("--step-wait", type=float, default=15)
    u.add_argument("--speed", type=float, default=1.0)
    u.add_argument("--timeout", type=int, default=90, help="max seconds to wait for the video after the clicks")
    u.add_argument("--settle", type=int, default=20)
    u.add_argument("--retries", type=int, default=2, help="extra tries per link (fresh page each time)")
    u.add_argument("--steps-dir", help="folder of recorded steps; each link uses the one recorded "
                   "on its own site (for alternatives on other sites), else the main steps file")
    u.add_argument("--pages", type=int, default=2, help="pages opened at the same time (finding streams)")
    u.add_argument("--parallel", type=int, default=2, help="videos downloading at the same time")
    u.add_argument("--threads", type=int, default=8, help="connections per video")
    u.add_argument("--limit", type=float, default=0, help="total speed limit in Mbps (0 = none)")
    u.add_argument("--control", help="JSON file with {\"limit_mbps\": X}, re-read every second")
    u.add_argument("--redownload", action="store_true", help="download again even if already done")
    u.add_argument("--polite", action=argparse.BooleanOptionalAction, default=True,
                   help="gentle on the site (default: on): 1 page and 1 video at a time, max 4 connections, "
                        f"max {POLITE_LIMIT_MBPS} Mbps, 1 retry round, pauses between pages, and a long "
                        "pause if the site pushes back. --no-polite uses your settings as given")
    u.add_argument("--pause", type=parse_pause, default=(8.0, 25.0),
                   help="polite mode: random pause in seconds between pages on the same site (default 8-25)")
    u.add_argument("--cooldown", type=int, default=600,
                   help="polite mode: seconds to pause a site that pushes back (default 600)")
    hd.add_sub_args(u)
    a = ap.parse_args()
    if a.cmd == "record":
        record(a.url, a.steps, a.chrome)
    else:
        run(a)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\nERROR: cancelled")
        sys.exit(130)
