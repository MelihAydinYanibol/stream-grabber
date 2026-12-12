#!/usr/bin/env python3
"""
Stream Grabber - a local app for stream_grab.py / bulk_grab.py / hls_download.py.

  python app.py            -> opens http://127.0.0.1:8777 in your browser

Keep this file in the same folder as the other three scripts.
Recorded steps are kept in ./steps, downloads go to ./downloads by default.
The job list is saved in ./.jobs, so it survives a restart; unfinished jobs can be resumed.
Set STREAM_GRABBER_DIR to keep steps / scripts / jobs / downloads in another folder.
Only reachable from this computer (binds to 127.0.0.1). Python standard library only.
"""
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
import uuid
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

HERE = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.abspath(os.environ.get("STREAM_GRABBER_DIR") or HERE)
STEPS_DIR = os.path.join(DATA, "steps")
GEN_DIR = os.path.join(DATA, "generators")
JOBS_DIR = os.path.join(DATA, ".jobs")
DEFAULT_OUT = os.path.join(DATA, "downloads")
PORT = int(os.environ.get("STREAM_GRABBER_PORT", "8777"))
PY = sys.executable
IS_WIN = os.name == "nt"

for d in (STEPS_DIR, JOBS_DIR, GEN_DIR):
    os.makedirs(d, exist_ok=True)

JOBS = {}
JOBS_LOCK = threading.Lock()


# ------------------------------------------------------------------ jobs
FINAL = ("ok", "skipped", "failed")
KEEP_LINES = 1500  # log lines kept in a saved job


class Job:
    def __init__(self, kind, title, cmd, meta=None, jid=None, start=True):
        self.id = jid or uuid.uuid4().hex[:8]
        self.kind, self.title, self.cmd = kind, title, cmd
        self.meta = meta or {}
        self.lines = []
        self.last_was_progress = False
        self.status = "running"
        self.waiting = False
        self.stopped = False
        self.started = time.time()
        self.ended = None
        self.p = {"pct": None, "current": "", "steps": [], "streams": 0, "files": [],
                  "summary": "", "error": "", "note": "", "total": None, "conf": {},
                  "rate": 0, "bytes": 0, "limit": 0, "rate_t": 0}
        self.lmap = {}  # bulk: link number -> {n, url, status, detail, pct}
        self.lock = threading.Lock()
        self.proc = None
        self.closing = False     # the app is shutting down: end as "interrupted"
        self.bytes_base = 0      # data downloaded by earlier runs (before a resume)
        self.session_base = 0   # data already counted before this app session
        self.dirty = True
        if start:
            self._start()

    # -- running
    def _start(self):
        env = dict(os.environ, PYTHONUNBUFFERED="1", PYTHONIOENCODING="utf-8")
        kw = dict(stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                  cwd=HERE, env=env)
        if IS_WIN:
            kw["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP | 0x08000000  # no console
        else:
            kw["start_new_session"] = True
        try:
            self.proc = subprocess.Popen(self.cmd, **kw)
        except OSError as e:
            with self.lock:
                self.status, self.ended, self.dirty = "failed", time.time(), True
                self.p["error"] = f"could not start: {e}"
            raise ValueError(f"Could not start the job: {e}")
        threading.Thread(target=self._read, daemon=True).start()

    @property
    def ctl_path(self):
        return os.path.join(JOBS_DIR, self.id + ".ctl")

    def _read(self):
        fd = self.proc.stdout.fileno()
        buf = b""
        while True:
            try:
                chunk = os.read(fd, 65536)
            except OSError:
                break
            if not chunk:
                break
            buf += chunk
            while True:
                m = re.search(rb"[\r\n]", buf)
                if not m:
                    break
                sep = buf[m.start():m.start() + 1]
                if sep == b"\r" and m.end() == len(buf):
                    break  # might be \r\n split across reads
                line = buf[:m.start()]
                buf = buf[m.end():]
                if sep == b"\r" and buf.startswith(b"\n"):
                    buf, sep = buf[1:], b"\n"
                self._add(line.decode("utf-8", "replace"), sep == b"\r")
        if buf:
            self._add(buf.decode("utf-8", "replace").strip("\r\n"), False)
        rc = self.proc.wait()
        with self.lock:
            self.waiting = False
            self.ended = time.time()
            self.p["rate"] = 0
            self.status = ("interrupted" if self.closing else "stopped" if self.stopped
                           else "done" if rc == 0 else "failed")
            self._unfinished_links()
            self.dirty = True
        try:
            os.remove(self.ctl_path)
        except OSError:
            pass
        self.save()

    def _unfinished_links(self):
        for l in self.lmap.values():  # anything still in progress didn't finish
            if l["status"] not in FINAL:
                l["status"], l["detail"], l["pct"] = "stopped", "not finished", None

    def _add(self, text, progress):
        with self.lock:
            if text.startswith("@@ "):
                try:
                    self._event(json.loads(text[3:]))
                except Exception:
                    pass
                return
            self.dirty = True
            if self.last_was_progress and self.lines:
                self.lines[-1] = text
            else:
                self.lines.append(text)
            self.last_was_progress = progress
            if len(self.lines) > 5000:
                del self.lines[:1000]
            self._parse(text)

    def _event(self, e):
        p, ev = self.p, e.get("ev")
        if ev == "rate":
            p["rate"], p["limit"], p["rate_t"] = e.get("bps", 0), e.get("limit", 0), time.time()
            p["bytes"] = self.bytes_base + e.get("total", 0)
        elif ev == "start":
            p["total"] = e.get("total")
            p["conf"] = {k: e.get(k) for k in ("pages", "parallel", "threads")}
            p["limit"] = e.get("limit", 0)
        elif ev == "link":
            l = self.lmap.setdefault(e["n"], {"n": e["n"], "url": e.get("url", ""), "status": "", "detail": "", "pct": None})
            if e.get("status") == "skipped" and l["status"] == "ok":
                pass  # resumed job: it was downloaded by an earlier run, keep it as done
            else:
                l["status"], l["detail"] = e.get("status", ""), e.get("detail", "")
            for k in ("line", "src", "nsrc", "cur"):
                if k in e:
                    l[k] = e[k]
            if l["status"] != "downloading":
                l["pct"] = None
            if l["status"] in ("ok", "skipped", "failed"):
                p["error"] = ""  # that link's errors live in its row
        elif ev == "prog":
            pct = int(100 * e.get("done", 0) / max(e.get("total", 1), 1))
            if "n" in e and e["n"] in self.lmap:
                self.lmap[e["n"]]["pct"] = pct
            else:
                p["pct"] = pct

    def _parse(self, t):
        p = self.p
        if t.startswith(">>"):
            self.waiting = True
        if "Checking streams" in t or t.startswith("Saved ") or "steps to" in t:
            self.waiting = False
        m = re.search(r"(\d+)/(\d+) \((\d+)%\)", t)
        if m and self.kind != "bulk":
            p["pct"] = int(m.group(3))
        m = re.search(r"step (\d+): click '(.*)' in (.*) \(after ([\d.]+)s\)", t)
        if m:
            p["steps"].append({"text": m.group(2), "where": m.group(3), "delay": m.group(4)})
        if "caught stream" in t or "stream seen" in t:
            p["streams"] += 1
        s = re.sub(r"^\[\d+/\d+\]\s*", "", t.strip())
        m = re.match(r"^ERROR: (.*)", s)
        if m:
            p["error"] = m.group(1)
        if s.startswith(("Resuming:", "Retrying the missing", "MP4 conversion failed",
                         "ffmpeg not found", "Speed limit changed", "Polite mode:")):
            p["note"] = s
        m = re.match(r"^Done: (.*)$", t)
        if m:
            p["files"].append(os.path.basename(m.group(1)))
            p["pct"] = 100
        if t.startswith("Finished:"):
            p["summary"] = t

    def live_rate(self):
        with self.lock:
            fresh = self.status == "running" and time.time() - self.p["rate_t"] < 3
            return self.p["rate"] if fresh else 0

    def set_limit(self, mbps):
        with open(self.ctl_path, "w", encoding="utf-8") as f:
            json.dump({"limit_mbps": mbps}, f)
        with self.lock:
            self.p["limit"] = mbps * 1_000_000 / 8

    def send_enter(self):
        try:
            self.proc.stdin.write(b"\n")
            self.proc.stdin.flush()
        except Exception:
            pass

    def stop(self):
        self.stopped = True
        try:
            if IS_WIN:
                subprocess.run(["taskkill", "/PID", str(self.proc.pid), "/T", "/F"],
                               capture_output=True)
            else:
                os.killpg(self.proc.pid, signal.SIGTERM)
        except Exception:
            try:
                self.proc.kill()
            except Exception:
                pass

    # -- resume
    def resume_problem(self):
        """Why this job can't be resumed, or None if it can."""
        if self.kind not in ("single", "bulk"):
            return "only downloads can be resumed"
        if self.status not in ("stopped", "failed", "interrupted"):
            return "the job is " + self.status
        if self.kind == "bulk":
            i = self.cmd.index("run")
            if not os.path.exists(self.cmd[i + 1]):
                return "its saved link list is gone"
            if not os.path.exists(self.cmd[i + 2]):
                return f"the recorded steps '{os.path.basename(self.cmd[i + 2])[:-5]}' were deleted"
        return None

    def resume(self):
        with self.lock:
            problem = self.resume_problem()
            if problem:
                raise ValueError("Can't resume: " + problem)
            # never re-download what an earlier run already finished
            self.cmd = [c for c in self.cmd if c != "--redownload"]
            self.bytes_base = self.p["bytes"]
            self.lines.append(f"──── resumed at {time.strftime('%H:%M:%S')} ────")
            self.last_was_progress = False
            self.status, self.stopped, self.closing, self.waiting = "running", False, False, False
            self.ended = None
            self.p.update(error="", summary="", note="", rate=0, rate_t=0)
            if self.kind == "single":
                self.p.update(pct=None, streams=0)
            self.dirty = True
        self._start()

    # -- saving
    @property
    def save_path(self):
        return os.path.join(JOBS_DIR, self.id + ".job.json")

    def to_dict(self):
        with self.lock:
            return {"v": 1, "id": self.id, "kind": self.kind, "title": self.title, "cmd": self.cmd,
                    "meta": self.meta, "status": self.status, "started": self.started, "ended": self.ended,
                    "p": self.p, "lmap": list(self.lmap.values()), "lines": self.lines[-KEEP_LINES:],
                    "bytes_base": self.bytes_base}

    def save(self):
        if self.kind == "setup":
            return
        try:
            d = self.to_dict()
            self.dirty = False
            tmp = self.save_path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(d, f, ensure_ascii=False)
            os.replace(tmp, self.save_path)
        except Exception as e:  # a full disk must not break the app
            print(f"(couldn't save job {self.id}: {e})")

    @classmethod
    def restore(cls, d):
        j = cls(d["kind"], d["title"], d["cmd"], d.get("meta"), d["id"], start=False)
        j.started, j.ended = d.get("started") or time.time(), d.get("ended")
        j.p.update(d.get("p") or {})
        j.p.update(rate=0, rate_t=0)
        j.lmap = {l["n"]: l for l in d.get("lmap") or []}
        j.lines = list(d.get("lines") or [])
        j.bytes_base = d.get("bytes_base", 0)
        j.session_base = j.p.get("bytes", 0)
        j.status = d.get("status", "failed")
        if j.status == "running":  # the app was closed while it ran
            j.status = "interrupted"
            j.ended = j.ended or time.time()
            j._unfinished_links()
        j.dirty = False
        return j

    def delete_files(self):
        for path in (self.save_path, self.ctl_path, os.path.join(JOBS_DIR, self.id + ".txt")):
            try:
                os.remove(path)
            except OSError:
                pass

    def summary(self):
        problem = None if self.status == "running" else self.resume_problem()
        with self.lock:
            p = json.loads(json.dumps(self.p))
            p["links"] = [dict(v) for _, v in sorted(self.lmap.items())]
            fresh = self.status == "running" and time.time() - self.p["rate_t"] < 3
            p["rate"] = self.p["rate"] if fresh else 0
            return {"id": self.id, "kind": self.kind, "title": self.title, "status": self.status,
                    "waiting": self.waiting, "started": self.started, "ended": self.ended,
                    "progress": p, "meta": self.meta, "resumable": problem is None and self.status != "running",
                    "session_bytes": max(0, self.p["bytes"] - self.session_base)}


def start_job(kind, title, cmd, meta=None, jid=None):
    j = Job(kind, title, cmd, meta, jid)
    with JOBS_LOCK:
        JOBS[j.id] = j
    return j


def load_jobs():
    """Bring back the job list saved by earlier runs of the app."""
    for f in os.listdir(JOBS_DIR):
        if not f.endswith(".job.json"):
            continue
        try:
            with open(os.path.join(JOBS_DIR, f), encoding="utf-8") as fh:
                j = Job.restore(json.load(fh))
            JOBS[j.id] = j
            if j.status == "interrupted":
                j.save()
        except Exception as e:
            print(f"(skipped an unreadable saved job {f}: {e})")


def job_saver():
    while True:
        time.sleep(2)
        with JOBS_LOCK:
            jobs = [j for j in JOBS.values() if j.dirty]
        for j in jobs:
            j.save()


def shutdown_jobs():
    """App is closing: stop running jobs and remember them as interrupted (resumable)."""
    for j in list(JOBS.values()):
        if j.status == "running":
            j.closing = True
            with j.lock:
                j.status, j.ended = "interrupted", time.time()
                j._unfinished_links()
            j.save()
            j.stop()


# ------------------------------------------------------------------ network meter
NET = {"hist": [0] * 90, "bps": 0}


def net_sampler():
    while True:
        time.sleep(1)
        with JOBS_LOCK:
            jobs = list(JOBS.values())
        bps = sum(j.live_rate() for j in jobs)
        NET["bps"] = bps
        NET["hist"] = NET["hist"][1:] + [bps]


threading.Thread(target=net_sampler, daemon=True).start()
SESSION_BYTES = {"finished": 0}


# ------------------------------------------------------------------ helpers
def safe_name(s):
    s = re.sub(r"[^\w .-]", "", s or "", flags=re.UNICODE).strip(" .")
    return s[:80]


def steps_path(name):
    n = safe_name(name)
    if not n:
        raise ValueError("bad name")
    return os.path.join(STEPS_DIR, n + ".json")


def list_steps():
    out = []
    for f in sorted(os.listdir(STEPS_DIR)):
        if f.endswith(".json"):
            try:
                with open(os.path.join(STEPS_DIR, f), encoding="utf-8") as fh:
                    d = json.load(fh)
                out.append({"name": f[:-5], "count": len(d.get("steps", [])),
                            "recorded_on": d.get("recorded_on", ""),
                            "mtime": os.path.getmtime(os.path.join(STEPS_DIR, f))})
            except Exception:
                pass
    return out


def gen_path(name):
    n = safe_name(name)
    if not n:
        raise ValueError("Give the script a name")
    return os.path.join(GEN_DIR, n + ".py")


def list_gens():
    return sorted(f[:-3] for f in os.listdir(GEN_DIR) if f.endswith(".py"))


def run_generator(code, timeout):
    """Run the user's link script; every printed line starting with http is a link."""
    path = os.path.join(JOBS_DIR, "gen_" + uuid.uuid4().hex[:8] + ".py")
    with open(path, "w", encoding="utf-8") as f:
        f.write(code)
    env = dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONUNBUFFERED="1")
    t0 = time.time()
    timed_out = False
    try:
        r = subprocess.run([PY, "-u", path], cwd=HERE, env=env, capture_output=True,
                           timeout=timeout, stdin=subprocess.DEVNULL)
        out, err, rc = r.stdout, r.stderr, r.returncode
    except subprocess.TimeoutExpired as e:
        out, err, rc, timed_out = e.stdout or b"", e.stderr or b"", None, True
    finally:
        try:
            os.remove(path)
        except OSError:
            pass
    out = out.decode("utf-8", "replace")
    err = err.decode("utf-8", "replace").replace(path, "<your script>")
    links, other, seen = [], [], set()
    for line in out.splitlines():
        line = line.strip()
        if line.startswith(("http://", "https://")):
            if line not in seen:
                seen.add(line)
                links.append(line)
        elif line:
            other.append(line)
    return {"links": links[:50000], "other": other[-200:], "stderr": err[-8000:], "rc": rc,
            "timed_out": timed_out, "seconds": round(time.time() - t0, 2),
            "dupes": sum(1 for l in out.splitlines() if l.strip().startswith("http")) - len(links)}


def list_files(folder):
    folder = folder or DEFAULT_OUT
    if not os.path.isdir(folder):
        return []
    out = []
    names = os.listdir(folder)
    for f in names:
        fp = os.path.join(folder, f)
        if os.path.isfile(fp) and f.lower().endswith((".mp4", ".ts", ".mkv", ".webm", ".mov", ".m4v", ".ogv", ".avi", ".flv")):
            stem = os.path.splitext(f)[0] + "."
            subs = sum(1 for g in names if g.startswith(stem) and g.lower().endswith((".srt", ".vtt")))
            out.append({"name": f, "size": os.path.getsize(fp), "mtime": os.path.getmtime(fp), "subs": subs})
    out.sort(key=lambda x: -x["mtime"])
    return out[:200]


def deps():
    def has(mod):
        try:
            __import__(mod)
            return True
        except Exception:
            return False
    pw = has("playwright")
    browser = False
    if pw:
        cache = os.environ.get("PLAYWRIGHT_BROWSERS_PATH") or (
            os.path.join(os.environ.get("LOCALAPPDATA", ""), "ms-playwright") if IS_WIN else
            os.path.expanduser("~/Library/Caches/ms-playwright") if sys.platform == "darwin" else
            os.path.expanduser("~/.cache/ms-playwright"))
        browser = os.path.isdir(cache) and any(n.startswith("chromium") for n in os.listdir(cache))
    scripts = all(os.path.exists(os.path.join(HERE, s))
                  for s in ("hls_download.py", "stream_grab.py", "bulk_grab.py"))
    return {"playwright": pw, "browser": browser, "cryptography": has("cryptography"),
            "ffmpeg": bool(shutil.which("ffmpeg")), "scripts": scripts}


def open_folder(path):
    os.makedirs(path, exist_ok=True)
    if IS_WIN:
        os.startfile(path)  # noqa
    elif sys.platform == "darwin":
        subprocess.Popen(["open", path])
    else:
        subprocess.Popen(["xdg-open", path])


def common_flags(d):
    f = []
    if d.get("chrome"):
        f.append("--chrome")
    return f


def num(d, key, default, lo, hi, cast=int):
    try:
        v = cast(d.get(key) if d.get(key) not in (None, "") else default)
    except (TypeError, ValueError):
        raise ValueError(f"'{key}' must be a number")
    return max(lo, min(hi, v))


def speed_flags(d, jid):
    return ["--threads", str(num(d, "threads", 8, 1, 64)),
            "--limit", f"{num(d, 'limit', 0, 0, 100000, float):g}",
            "--control", os.path.join(JOBS_DIR, jid + ".ctl")]


def grab_flags(d):
    f = ["--quality", str(d.get("quality") or "best")]
    if d.get("match"):
        f += ["--match", d["match"]]
    if d.get("min_length") not in (None, ""):
        f += ["--min-length", str(d["min_length"])]
    if d.get("min_size") not in (None, ""):
        f += ["--min-size", f"{num(d, 'min_size', 20, 0, 100000, float):g}"]
    if d.get("subs") is False:
        f.append("--no-subs")
    langs = ",".join(re.findall(r"[A-Za-z0-9-]+", str(d.get("sub_langs") or "")))
    if langs:
        f += ["--sub-langs", langs]
    if d.get("sub_format") in ("srt", "vtt"):
        f += ["--sub-format", d["sub_format"]]
    for key, flag in (("settle", "--settle"), ("timeout", "--timeout")):
        if d.get(key) not in (None, ""):
            f += [flag, str(num(d, key, 20, 1, 3600))]
    return f


# ------------------------------------------------------------------ HTTP
class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, code, body, ctype="application/json"):
        data = body if isinstance(body, bytes) else (
            body.encode() if isinstance(body, str) else json.dumps(body).encode())
        self.send_response(code)
        self.send_header("Content-Type", ctype + "; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        return json.loads(self.rfile.read(n) or b"{}")

    def _host_ok(self):
        # Refuse requests that reach us under another name (DNS-rebinding protection).
        host = (self.headers.get("Host") or "").lower()
        return host in (f"127.0.0.1:{PORT}", f"localhost:{PORT}")

    def _safe(self, fn):
        if not self._host_ok():
            return self._send(403, {"error": "forbidden host"})
        try:
            fn()
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as e:
            try:
                self._send(500, {"error": f"{e.__class__.__name__}: {e}"})
            except Exception:
                pass

    def _guard(self):
        # Blocks other websites from driving this app (they can't set this header cross-site).
        if self.headers.get("X-App") != "1":
            self._send(403, {"error": "forbidden"})
            return False
        return True

    def do_GET(self):
        self._safe(self._get)

    def do_POST(self):
        self._safe(self._post_entry)

    def do_DELETE(self):
        self._safe(self._delete)

    def _get(self):
        u = urlparse(self.path)
        q = parse_qs(u.query)
        if u.path == "/":
            return self._send(200, PAGE, "text/html")
        if u.path == "/api/state":
            with JOBS_LOCK:
                jobs = [j.summary() for j in JOBS.values()]
            jobs.sort(key=lambda j: -j["started"])
            out = q.get("out", [DEFAULT_OUT])[0] or DEFAULT_OUT
            net = {"bps": NET["bps"], "hist": NET["hist"],
                   "bytes": SESSION_BYTES["finished"] + sum(j["session_bytes"] for j in jobs)}
            return self._send(200, {"jobs": jobs, "steps": list_steps(), "deps": deps(), "gens": list_gens(), "net": net,
                                    "files": list_files(out), "default_out": DEFAULT_OUT})
        m = re.match(r"^/api/jobs/(\w+)/log$", u.path)
        if m:
            j = JOBS.get(m.group(1))
            if not j:
                return self._send(404, {"error": "no job"})
            have = int(q.get("have", ["0"])[0])
            with j.lock:
                start = max(0, min(have, len(j.lines)) - 1)
                return self._send(200, {"start": start, "lines": j.lines[start:],
                                        "total": len(j.lines)})
        m = re.match(r"^/api/gens/(.+)$", u.path)
        if m:
            from urllib.parse import unquote
            try:
                with open(gen_path(unquote(m.group(1))), encoding="utf-8") as f:
                    return self._send(200, {"code": f.read()})
            except Exception as e:
                return self._send(404, {"error": str(e)})
        m = re.match(r"^/api/steps/(.+)$", u.path)
        if m:
            from urllib.parse import unquote
            try:
                with open(steps_path(unquote(m.group(1))), encoding="utf-8") as f:
                    return self._send(200, json.load(f))
            except Exception as e:
                return self._send(404, {"error": str(e)})
        self._send(404, {"error": "not found"})

    def _delete(self):
        if not self._guard():
            return
        from urllib.parse import unquote
        u = urlparse(self.path)
        m = re.match(r"^/api/gens/(.+)$", u.path)
        if m:
            try:
                os.remove(gen_path(unquote(m.group(1))))
            except OSError:
                pass
            return self._send(200, {"ok": True})
        m = re.match(r"^/api/steps/(.+)$", u.path)
        if m:
            try:
                os.remove(steps_path(unquote(m.group(1))))
            except Exception:
                pass
            return self._send(200, {"ok": True})
        m = re.match(r"^/api/jobs/(\w+)$", u.path)
        if m:
            with JOBS_LOCK:
                j = JOBS.get(m.group(1))
                if j and j.status != "running":
                    SESSION_BYTES["finished"] += max(0, j.p["bytes"] - j.session_base)
                    del JOBS[j.id]
                    j.delete_files()
            return self._send(200, {"ok": True})
        self._send(404, {"error": "not found"})

    def _post_entry(self):
        if not self._guard():
            return
        u = urlparse(self.path)
        try:
            d = self._body()
        except Exception:
            return self._send(400, {"error": "bad json"})
        try:
            return self._post(u.path, d)
        except ValueError as e:
            return self._send(400, {"error": str(e)})

    def _post(self, path, d):
        if path == "/api/single":
            url = (d.get("url") or "").strip()
            if not url.startswith("http"):
                raise ValueError("Enter a link starting with http")
            out_dir = d.get("out") or DEFAULT_OUT
            os.makedirs(out_dir, exist_ok=True)
            name = safe_name(d.get("name")) or time.strftime("video_%Y%m%d_%H%M%S")
            out = os.path.join(out_dir, name + ".mp4")
            cmd = [PY, "-u", os.path.join(HERE, "stream_grab.py"), url, "-o", out]
            cmd += grab_flags(d) + common_flags(d)
            if d.get("show", True):
                cmd.append("--show")
            jid = uuid.uuid4().hex[:8]
            cmd += speed_flags(d, jid) + ["--events"]
            j = start_job("single", name, cmd, {"url": url, "show": bool(d.get("show", True))}, jid)
            return self._send(200, {"id": j.id})

        if path == "/api/record":
            url = (d.get("url") or "").strip()
            if not url.startswith("http"):
                raise ValueError("Enter a link starting with http")
            name = safe_name(d.get("name")) or time.strftime("steps_%Y%m%d_%H%M")
            cmd = [PY, "-u", os.path.join(HERE, "bulk_grab.py"), "record", url,
                   steps_path(name)] + common_flags(d)
            j = start_job("record", name, cmd, {"url": url, "steps": name})
            return self._send(200, {"id": j.id})

        if path == "/api/bulk":
            links = [l.strip() for l in (d.get("links") or "").splitlines()
                     if l.strip().startswith("http")]  # a line may hold alternatives: a | b | c
            if not links:
                raise ValueError("Add at least one link")
            sp = steps_path(d.get("steps") or "")
            if not os.path.exists(sp):
                raise ValueError("Choose a recorded steps file")
            jid = uuid.uuid4().hex[:8]
            lf = os.path.join(JOBS_DIR, jid + ".txt")  # kept with the job, so it can be resumed
            with open(lf, "w", encoding="utf-8") as f:
                f.write("\n".join(links) + "\n")
            out_dir = d.get("out") or DEFAULT_OUT
            cmd = [PY, "-u", os.path.join(HERE, "bulk_grab.py"), "run", lf, sp, "-o", out_dir]
            cmd += grab_flags(d) + common_flags(d)
            if d.get("show"):
                cmd.append("--show")
            if d.get("redownload"):
                cmd.append("--redownload")
            if d.get("auto_steps", True):
                cmd += ["--steps-dir", STEPS_DIR]
            for key, flag in (("step_wait", "--step-wait"), ("speed", "--speed"), ("retries", "--retries")):
                if d.get(key) not in (None, ""):
                    cmd += [flag, str(d[key])]
            cmd += speed_flags(d, jid)
            cmd += ["--pages", str(num(d, "pages", 2, 1, 10)), "--parallel", str(num(d, "parallel", 2, 1, 20))]
            if d.get("polite", True):
                lo = num(d, "pause_min", 8, 0, 3600, float)
                hi = max(lo, num(d, "pause_max", 25, 0, 3600, float))
                cmd += ["--polite", "--pause", f"{lo:g}-{hi:g}"]
            else:
                cmd.append("--no-polite")
            req = {k: v for k, v in d.items() if k != "links"}
            j = start_job("bulk", d.get("title") or f"{len(links)} links · {d.get('steps')}", cmd,
                          {"count": len(links), "steps": d.get("steps"), "req": req}, jid)
            return self._send(200, {"id": j.id})

        if path == "/api/generate":
            code = d.get("code") or ""
            if not code.strip():
                raise ValueError("The script is empty")
            try:
                timeout = max(1, min(int(d.get("timeout") or 60), 600))
            except ValueError:
                timeout = 60
            return self._send(200, run_generator(code, timeout))

        m = re.match(r"^/api/gens/(.+)$", path)
        if m:
            from urllib.parse import unquote
            with open(gen_path(unquote(m.group(1))), "w", encoding="utf-8") as f:
                f.write(d.get("code") or "")
            return self._send(200, {"ok": True})

        if path == "/api/setup":
            what = d.get("what")
            if what == "packages":
                cmd = [PY, "-m", "pip", "install", "playwright", "cryptography"]
            elif what == "browser":
                cmd = [PY, "-m", "playwright", "install", "chromium"]
            else:
                raise ValueError("unknown setup step")
            j = start_job("setup", "Install " + what, cmd)
            return self._send(200, {"id": j.id})

        m = re.match(r"^/api/jobs/(\w+)/limit$", path)
        if m:
            j = JOBS.get(m.group(1))
            if not j or j.status != "running":
                raise ValueError("That job isn't running")
            j.set_limit(num(d, "mbps", 0, 0, 100000, float))
            return self._send(200, {"ok": True})

        m = re.match(r"^/api/jobs/(\w+)/resume$", path)
        if m:
            j = JOBS.get(m.group(1))
            if not j:
                return self._send(404, {"error": "no job"})
            j.resume()
            return self._send(200, {"id": j.id})

        if path == "/api/resume-all":
            done = []
            for j in sorted(JOBS.values(), key=lambda x: x.started):
                if j.status == "interrupted" and j.resume_problem() is None:
                    j.resume()
                    done.append(j.id)
            return self._send(200, {"ids": done})

        m = re.match(r"^/api/jobs/(\w+)/(enter|stop)$", path)
        if m:
            j = JOBS.get(m.group(1))
            if not j:
                return self._send(404, {"error": "no job"})
            j.send_enter() if m.group(2) == "enter" else j.stop()
            return self._send(200, {"ok": True})

        m = re.match(r"^/api/steps/(.+)$", path)
        if m:
            steps = d.get("steps")
            if not isinstance(steps, list):
                raise ValueError("steps must be a list")
            from urllib.parse import unquote
            p = steps_path(unquote(m.group(1)))
            old = {}
            if os.path.exists(p):
                with open(p, encoding="utf-8") as f:
                    old = json.load(f)
            old["steps"] = steps
            with open(p, "w", encoding="utf-8") as f:
                json.dump(old, f, indent=2, ensure_ascii=False)
            return self._send(200, {"ok": True})

        if path == "/api/open":
            open_folder(d.get("out") or DEFAULT_OUT)
            return self._send(200, {"ok": True})
        self._send(404, {"error": "not found"})


# ------------------------------------------------------------------ page
PAGE = r"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Stream Grabber</title>
<style>
:root{--bg:#0f1115;--panel:#171a21;--panel2:#1e222b;--line:#2a2f3a;--text:#e6e8ee;--dim:#8b93a5;
--acc:#4fd1a5;--acc2:#2bb38a;--warn:#f5b84a;--bad:#f06a6a;--r:10px}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--text);
font:14px/1.45 system-ui,-apple-system,"Segoe UI",Roboto,sans-serif}
header{display:flex;align-items:center;gap:14px;padding:14px 22px;border-bottom:1px solid var(--line)}
header h1{font-size:17px;margin:0;font-weight:650;letter-spacing:.2px}
.logo{width:26px;height:26px;border-radius:7px;background:linear-gradient(135deg,var(--acc),#3b82f6);
display:grid;place-items:center;color:#06120d;font-weight:800;font-size:14px}
.deps{margin-left:auto;display:flex;gap:6px;flex-wrap:wrap}
.pill{font-size:12px;padding:3px 9px;border-radius:99px;background:var(--panel2);color:var(--dim);border:1px solid var(--line)}
.pill.ok{color:var(--acc)}.pill.no{color:var(--bad);border-color:#5a2a2a}.pill.warn{color:var(--warn);border-color:#5b4a1c}
.deps{position:relative}.deps>.pill{cursor:pointer;user-select:none;padding:5px 11px;font-size:12.5px}
.depmenu{display:none;position:absolute;right:0;top:calc(100% + 6px);z-index:8;min-width:300px;background:var(--panel);
border:1px solid var(--line);border-radius:10px;padding:6px;box-shadow:0 10px 30px rgba(0,0,0,.45)}
.deps:hover .depmenu,.deps.open .depmenu{display:block}
.deps::after{content:"";position:absolute;left:0;right:0;top:100%;height:8px}
.dep{display:flex;gap:10px;align-items:flex-start;padding:7px 9px;border-radius:7px;font-size:13px}
.dep+.dep{border-top:1px solid var(--line)}.dep i{font-style:normal;width:14px}.dep.ok i{color:var(--acc)}.dep.no i{color:var(--bad)}.dep.opt i{color:var(--warn)}
.dep div{flex:1}.dep small{display:block;color:var(--dim);font-size:11.5px}
main{display:grid;grid-template-columns:minmax(380px,460px) 1fr;gap:18px;padding:18px 22px;max-width:1500px;margin:auto}
@media(max-width:900px){main{grid-template-columns:1fr}}
.card{background:var(--panel);border:1px solid var(--line);border-radius:var(--r)}
.tabs{display:flex;border-bottom:1px solid var(--line)}
.tab{flex:1;padding:11px 6px;text-align:center;cursor:pointer;color:var(--dim);border-bottom:2px solid transparent;font-weight:550}
.tab.on{color:var(--text);border-color:var(--acc)}
.pane{padding:16px;display:none}.pane.on{display:block}
label{display:block;font-size:12px;color:var(--dim);margin:12px 0 5px}
input,select,textarea{width:100%;background:var(--panel2);border:1px solid var(--line);color:var(--text);
border-radius:8px;padding:9px 10px;font:inherit}
textarea{min-height:150px;resize:vertical;font-family:ui-monospace,Consolas,monospace;font-size:12.5px}
input:focus,select:focus,textarea:focus{outline:none;border-color:var(--acc2)}
.row{display:flex;gap:10px}.row>*{flex:1}
.check{display:flex;align-items:center;gap:8px;margin-top:12px;color:var(--text);font-size:13px}
.check input{width:auto}
button{background:var(--panel2);color:var(--text);border:1px solid var(--line);border-radius:8px;
padding:8px 14px;font:inherit;cursor:pointer}
button:hover{border-color:#3a4150}
button.primary{background:var(--acc);color:#06120d;border:none;font-weight:650;padding:10px 16px}
button.primary:hover{background:#63dcb3}
button.danger{color:var(--bad)}
button.big{width:100%;margin-top:16px}
.hint{font-size:12.5px;color:var(--dim);margin:6px 0 0}
details{margin-top:12px}summary{cursor:pointer;color:var(--dim);font-size:13px}
.err{color:var(--bad);font-size:13px;margin-top:10px;min-height:1em}
.right{display:flex;flex-direction:column;gap:18px;min-width:0}
.sec-h{display:flex;align-items:center;justify-content:space-between;padding:12px 16px;border-bottom:1px solid var(--line)}
.sec-h h2{font-size:14px;margin:0;font-weight:650}
.jobs{display:flex;flex-direction:column}
.job{display:grid;grid-template-columns:1fr auto;gap:4px 12px;padding:11px 16px;border-bottom:1px solid var(--line);cursor:pointer}
.job:last-child{border-bottom:none}.job:hover{background:#1b1f27}.job.sel{background:#1d2430}
.job .t{font-weight:600;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.job .s{font-size:12px;color:var(--dim)}
.badge{font-size:11.5px;padding:2px 8px;border-radius:99px;align-self:start;background:var(--panel2)}
.b-running{color:#7cc4ff}.b-done{color:var(--acc)}.b-failed{color:var(--bad)}.b-stopped{color:var(--dim)}.b-wait,.b-interrupted{color:var(--warn)}
.jnote{display:none;align-items:center;gap:10px;padding:10px 16px;border-bottom:1px solid var(--line);background:#2a2414;color:#f3d9a0;font-size:13px}
.jnote span{flex:1}
.bar{height:6px;background:var(--panel2);border-radius:9px;overflow:hidden;grid-column:1/-1}
.bar>i{display:block;height:100%;background:var(--acc);transition:width .4s}
.empty{padding:22px 16px;color:var(--dim);text-align:center}
.detail{padding:14px 16px}
.wait{background:#2a2414;border:1px solid #5b4a1c;border-radius:9px;padding:12px 14px;margin-bottom:12px;
display:flex;gap:12px;align-items:center}
.wait p{margin:0;flex:1;color:#f3d9a0}
.kv{display:flex;flex-wrap:wrap;gap:18px;margin-bottom:12px;font-size:13px}
.kv b{display:block;font-size:11px;color:var(--dim);font-weight:500}
.log{background:#0b0d11;border:1px solid var(--line);border-radius:8px;padding:10px 12px;height:300px;overflow:auto;
font:12px/1.5 ui-monospace,Consolas,monospace;white-space:pre-wrap;word-break:break-all;color:#c9cfdb}
.log .e{color:var(--bad)}.log .g{color:var(--acc)}.log .y{color:var(--warn)}
.steps-live{margin:0 0 12px;padding:0;list-style:none;display:flex;flex-direction:column;gap:4px}
.steps-live li{background:var(--panel2);border-radius:7px;padding:6px 10px;font-size:13px}
.steps-live li span{color:var(--dim);font-size:12px}
table{width:100%;border-collapse:collapse;font-size:13px}
td,th{padding:7px 6px;border-bottom:1px solid var(--line);text-align:left}
th{color:var(--dim);font-weight:500;font-size:12px}
td input{padding:4px 6px;width:64px}
.files{max-height:260px;overflow:auto}
.file{display:flex;justify-content:space-between;padding:8px 16px;border-bottom:1px solid var(--line);font-size:13px}
.file span{color:var(--dim)}
.slist .it{display:flex;align-items:center;gap:8px;padding:9px 10px;border:1px solid var(--line);border-radius:8px;margin-bottom:8px;cursor:pointer}
.slist .it:hover{border-color:#3a4150}.slist .it.sel{border-color:var(--acc2)}
.slist .it div{flex:1;min-width:0}.slist .it small{color:var(--dim);display:block;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.meter{display:flex;align-items:center;gap:10px;margin-left:auto;padding:4px 12px 4px 8px;border:1px solid var(--line);border-radius:10px;background:var(--panel)}
.meter canvas{display:block}.meter b{font-size:15px;font-variant-numeric:tabular-nums;display:block;min-width:92px}
.meter small{color:var(--dim);font-size:11.5px;display:block}
.deps{margin-left:0!important}
.ctl{display:flex;align-items:center;gap:8px;flex-wrap:wrap;margin-bottom:12px;padding:9px 12px;background:var(--panel2);border-radius:9px;font-size:13px}
.ctl input{width:90px;padding:5px 8px}.ctl .sp{flex:1}
.pctc{font-variant-numeric:tabular-nums;color:var(--dim);font-size:12px;margin-left:6px}
.c-opening,.c-downloading{color:#7cc4ff}.c-waiting,.c-queued{color:var(--dim)}.c-stopped{color:var(--dim)}
.chip{font-size:11.5px;padding:2px 8px;border-radius:99px;background:var(--panel2);white-space:nowrap}
.c-ok{color:var(--acc)}.c-failed{color:var(--bad)}.c-skipped{color:var(--dim)}.c-working{color:#7cc4ff}.c-retrying{color:var(--warn)}
.ltable{max-height:260px;overflow:auto;margin-bottom:12px;border:1px solid var(--line);border-radius:8px}
.ltable table td{vertical-align:top}.ltable .u{max-width:280px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;font-family:ui-monospace,Consolas,monospace;font-size:12px}
.ltable .dt{color:var(--dim);font-size:12px;word-break:break-word}
.errbox{background:#2a1717;border:1px solid #5a2a2a;color:#ffb4b4;border-radius:9px;padding:10px 13px;margin-bottom:12px;font-size:13px;white-space:pre-wrap}
.notebox{background:#1d2430;border:1px solid #2f3b50;color:#b9cff0;border-radius:9px;padding:8px 13px;margin-bottom:12px;font-size:13px}
.actions{display:flex;gap:8px;flex-wrap:wrap;margin-bottom:12px}
.banner{position:sticky;top:0;z-index:5;background:#5a2a2a;color:#fff;padding:9px 22px;font-weight:550;display:none}
.toast{position:fixed;bottom:18px;left:50%;transform:translateX(-50%);background:#2a1717;border:1px solid #7a3a3a;color:#ffd0d0;
padding:10px 16px;border-radius:9px;display:none;max-width:80vw;z-index:9}
.toast.good{background:#14271f;border-color:#2b6b52;color:#bff0da}
.code{min-height:300px;font-size:13px;line-height:1.5;tab-size:4;white-space:pre;overflow:auto}
.gen-out{margin-top:12px}.gen-out .sum{font-size:13px;margin-bottom:8px}
.gen-list{max-height:180px;overflow:auto;background:#0b0d11;border:1px solid var(--line);border-radius:8px;padding:8px 10px;
font:12px/1.55 ui-monospace,Consolas,monospace;white-space:pre;color:#c9cfdb}
.stderr{background:#1a0f0f;border-color:#5a2a2a;color:#ffb4b4;white-space:pre-wrap;margin-bottom:8px}
.small{padding:5px 10px;font-size:12.5px}
input:disabled{opacity:.45;cursor:not-allowed}
.polite{background:#14271f;border:1px solid #2b6b52;border-radius:9px;padding:10px 12px;margin-top:12px}
.polite .check{margin-top:0}.polite .hint{margin:6px 0 0}
.polite .row label{margin-top:8px}
.setup{background:#2a1717;border:1px solid #5a2a2a;border-radius:var(--r);padding:12px 16px;display:none}
.setup p{margin:0 0 8px}
</style></head><body>
<div class="banner" id="banner">The app has stopped running. Start it again with  python app.py  — this page reconnects by itself.</div>
<div class="toast" id="toast"></div>
<header><div class="logo">▼</div><h1>Stream Grabber</h1>
<div class="meter" title="Current download speed of all running jobs"><canvas id="spark" width="150" height="30"></canvas>
<div><b id="rate">0 Mbps</b><small id="tot">0 MB this session</small></div></div>
<div class="deps" id="deps"></div></header>
<main>
<div>
 <div class="setup card" id="setup"><p><b>Setup needed.</b> <span id="setupMsg"></span></p>
  <button id="instPk">Install packages</button> <button id="instBr">Install browser</button></div>
 <div class="card" style="margin-top:0" id="formsCard">
  <div class="tabs">
   <div class="tab on" data-t="single">One video</div><div class="tab" data-t="record">Record</div>
   <div class="tab" data-t="gen">Links</div><div class="tab" data-t="bulk">Bulk</div><div class="tab" data-t="steps">Steps</div></div>

  <div class="pane on" id="p-single">
   <label>Video page link</label><input id="s-url" placeholder="https://...">
   <div class="row"><div><label>File name (optional)</label><input id="s-name" placeholder="auto"></div>
   <div><label>Quality</label><select id="s-q" class="qsel"></select></div></div>
   <div class="row"><div><label>Connections</label><input id="s-threads" class="pers" type="number" value="8" min="1" max="64"></div>
   <div><label>Speed limit (Mbps, 0 = none)</label><input id="s-limit" class="pers" type="number" value="0" min="0" step="any"></div></div>
   <label class="check"><input type="checkbox" id="s-show" checked> Show browser window (you click through steps & ads)</label>
   <label class="check"><input type="checkbox" class="subs-cb" checked> Download subtitles (when the video has them)</label>
   <details><summary>Advanced</summary>
    <div class="row"><div><label>Only streams containing</label><input id="s-match" placeholder="e.g. vidmoly"></div>
    <div><label>Ignore shorter than (s)</label><input id="s-min" type="number" value="90"></div></div>
    <div class="row"><div><label>Ignore video files smaller than (MB)</label><input id="s-minsize" class="pers" type="number" value="20" min="0" step="any" title="Only for video files whose length can't be measured; ads are small"></div><div></div></div></details>
   <button class="primary big" id="s-go">Grab video</button><div class="err" id="s-err"></div>
  </div>

  <div class="pane" id="p-record">
   <p class="hint" style="margin-top:0">A browser opens. Click through everything as usual until the real video plays, then press <b>Finish recording</b>. Those clicks are then repeated on other links in <b>Bulk</b>.</p>
   <label>Example video page link</label><input id="r-url" placeholder="https://...">
   <label>Name for these steps</label><input id="r-name" placeholder="e.g. my-site">
   <button class="primary big" id="r-go">Start recording</button><div class="err" id="r-err"></div>
  </div>

  <div class="pane" id="p-gen">
   <p class="hint" style="margin-top:0">Write Python that <b>prints one link per line</b>. Every printed line starting with http becomes a link; anything else is shown as a message. To give alternatives, print them on one line separated by <b>|</b>. Ctrl+Enter runs it.</p>
   <div class="row"><div><label>Saved scripts</label><select id="g-saved"></select></div>
   <div><label>Start from a template</label><select id="g-tpl"></select></div></div>
   <label>Script</label><textarea id="g-code" class="code" spellcheck="false"></textarea>
   <div class="row" style="align-items:end"><div><label>Name</label><input id="g-name" placeholder="e.g. my-show"></div>
   <div style="flex:0 0 auto;display:flex;gap:8px"><button id="g-save">Save</button><button id="g-del" class="danger">Delete</button></div></div>
   <div class="row" style="align-items:end"><div style="flex:0 0 140px"><label>Time limit (s)</label><input id="g-timeout" type="number" value="60" min="1" max="600"></div>
   <div><button class="primary big" id="g-run" style="margin-top:0">Run script</button></div></div>
   <div class="gen-out" id="g-out"></div>
  </div>

  <div class="pane" id="p-bulk">
   <label>Links (one per line) <span id="b-count"></span></label>
   <textarea id="b-links" placeholder="https://...&#10;https://site-a/ep2 | https://site-b/ep2"></textarea>
   <p class="hint">Alternatives for the same video go on the same line, separated by <b>|</b> — they're tried in order when the one before fails.</p>
   <div class="row"><div><label>Recorded steps</label><select id="b-steps"></select></div>
   <div><label>Quality</label><select id="b-q" class="qsel"></select></div></div>
   <div class="polite">
    <label class="check"><input type="checkbox" id="b-polite" checked> <b>Polite mode</b>&nbsp;(recommended)</label>
    <p class="hint" id="b-polite-hint"></p>
    <div class="row" id="b-pause-row"><div><label>Pause between pages, from (s)</label><input id="b-pmin" class="pers" type="number" value="8" min="0" max="3600"></div>
    <div><label>to (s)</label><input id="b-pmax" class="pers" type="number" value="25" min="0" max="3600"></div></div>
   </div>
   <div class="row"><div><label>Pages opened at once</label><input id="b-pages" class="pers" type="number" value="2" min="1" max="10" title="How many pages are opened at the same time to find the video streams"></div>
   <div><label>Videos downloading at once</label><input id="b-par" class="pers" type="number" value="2" min="1" max="20"></div></div>
   <div class="row"><div><label>Connections per video</label><input id="b-threads" class="pers" type="number" value="8" min="1" max="64"></div>
   <div><label>Speed limit, total (Mbps, 0 = none)</label><input id="b-limit" class="pers" type="number" value="0" min="0" step="any"></div></div>
   <p class="hint" id="b-speed-hint">Pages are only opened a little ahead of the downloads, so found links don't expire while waiting. You can change the speed limit while it runs.</p>
   <label class="check"><input type="checkbox" id="b-show"> Show browser while it works</label>
   <label class="check"><input type="checkbox" class="subs-cb" checked> Download subtitles (when the videos have them)</label>
   <label class="check"><input type="checkbox" id="b-auto" checked> Use the steps recorded on each link's own site (for alternatives on other sites)</label>
   <details><summary>Advanced</summary>
    <div class="row"><div><label>Only streams containing</label><input id="b-match" placeholder="e.g. vidmoly"></div>
    <div><label>Ignore shorter than (s)</label><input id="b-min" type="number" value="90"></div></div>
    <div class="row"><div><label>Ignore video files smaller than (MB)</label><input id="b-minsize" class="pers" type="number" value="20" min="0" step="any" title="Only for video files whose length can't be measured; ads are small"></div><div></div></div>
    <div class="row"><div><label>Wait for each button (s)</label><input id="b-wait" type="number" value="15"></div>
    <div><label>Speed (2 = twice as fast)</label><input id="b-speed" type="number" value="1" step="0.5"></div></div>
    <div class="row"><div><label>Extra tries per link</label><input id="b-retries" type="number" value="2" min="0" max="10"></div><div></div></div>
    <label class="check"><input type="checkbox" id="b-redl"> Download again even if already downloaded</label></details>
   <p class="hint">Links already downloaded into the same folder are skipped, so running a list again only does what's missing.</p>
   <button class="primary big" id="b-go">Download all</button><div class="err" id="b-err"></div>
  </div>

  <div class="pane" id="p-steps">
   <div class="slist" id="slist"></div>
   <div id="sedit"></div>
  </div>

  <div style="padding:0 16px 16px">
   <details><summary>Settings</summary>
    <label>Download folder</label><input id="g-out">
    <label class="check"><input type="checkbox" id="g-chrome"> Use my installed Google Chrome instead of the bundled browser</label>
    <div class="row"><div><label>Subtitle languages</label><input id="g-sublangs" placeholder="all — or e.g. en,tr"></div>
    <div><label>Subtitle format</label><select id="g-subfmt"><option value="srt">.srt (works everywhere)</option><option value="vtt">.vtt</option></select></div></div>
    <p class="hint">Used when <b>Download subtitles</b> is ticked. Subtitles are saved next to the video as <i>name.language.srt</i>, which players like VLC pick up by themselves.</p>
   </details></div>
 </div>
</div>

<div class="right">
 <div class="card"><div class="sec-h"><h2>Jobs</h2><button id="clearJobs">Clear finished</button></div>
  <div class="jnote" id="jnote"><span id="jnoteT"></span><button class="primary small" id="resumeAll">Resume all</button></div>
  <div class="jobs" id="jobs"></div></div>
 <div class="card" id="detailCard" style="display:none"><div class="sec-h"><h2 id="d-title"></h2>
  <div><button id="d-resume" class="primary small">Resume</button> <button id="d-stop" class="danger">Stop</button></div></div><div class="detail" id="detail"></div></div>
 <div class="card"><div class="sec-h"><h2>Downloads</h2><button id="openF">Open folder</button></div>
  <div class="files" id="files"></div></div>
</div>
</main>
<script>
const $=s=>document.querySelector(s), $$=s=>[...document.querySelectorAll(s)];
function h(tag,attrs={},...kids){const e=document.createElement(tag);for(const[k,v]of Object.entries(attrs)){
 if(k==='class')e.className=v;else if(k.startsWith('on'))e.addEventListener(k.slice(2),v);else if(v!==false&&v!=null)e.setAttribute(k,v===true?'':v)}
 for(const k of kids.flat()){if(k==null)continue;e.append(k.nodeType?k:document.createTextNode(k))}return e}
const store={get(k,d){try{const v=localStorage.getItem('sg:'+k);return v==null?d:JSON.parse(v)}catch(e){return d}},
 set(k,v){try{localStorage.setItem('sg:'+k,JSON.stringify(v))}catch(e){}}};
async function api(path,body,method){const r=await fetch(path,{method:method||(body?'POST':'GET'),
 headers:{'X-App':'1','Content-Type':'application/json'},body:body?JSON.stringify(body):undefined});
 const j=await r.json().catch(()=>({}));if(!r.ok)throw new Error(j.error||('HTTP '+r.status));return j}
let toastT;function toast(msg,good){const t=$('#toast');t.textContent=msg;t.className='toast'+(good?' good':'');t.style.display='block';
 clearTimeout(toastT);toastT=setTimeout(()=>t.style.display='none',good?2200:6000)}
async function act(fn){try{return await fn()}catch(e){toast(e.message==='Failed to fetch'?'Can’t reach the app – is it still running?':e.message)}}
const fmtSize=b=>b>1e9?(b/1e9).toFixed(2)+' GB':b>1e6?(b/1e6).toFixed(1)+' MB':Math.round(b/1e3)+' KB';
const ago=t=>{const s=Math.round(Date.now()/1000-t);return s<60?s+'s ago':s<3600?Math.round(s/60)+'m ago':Math.round(s/3600)+'h ago'};
const dur=(a,b)=>{const s=Math.round((b||Date.now()/1000)-a);return s<60?s+'s':Math.floor(s/60)+'m '+(s%60)+'s'};

// quality selects
$$('.qsel').forEach(s=>{for(const[v,t]of[['best','Best'],['1080','1080p'],['720','720p'],['480','480p'],['worst','Smallest']])s.append(h('option',{value:v},t));s.value=store.get('q','720')});
$$('.qsel').forEach(s=>s.onchange=()=>{store.set('q',s.value);$$('.qsel').forEach(o=>o.value=s.value)});
// tabs
$$('.tab').forEach(t=>t.onclick=()=>{$$('.tab').forEach(x=>x.classList.toggle('on',x===t));
 $$('.pane').forEach(p=>p.classList.toggle('on',p.id==='p-'+t.dataset.t));store.set('tab',t.dataset.t)});
const lastTab=store.get('tab','single');$$('.tab').find(t=>t.dataset.t===lastTab)?.click();
// settings
$('#g-chrome').checked=store.get('chrome',false);$('#g-chrome').onchange=e=>store.set('chrome',e.target.checked);
$('#g-out').value=store.get('out','');$('#g-out').onchange=e=>{store.set('out',e.target.value.trim());refresh()};
const outDir=()=>$('#g-out').value.trim();
$('#b-links').value=store.get('links','');
$('#b-links').oninput=e=>{store.set('links',e.target.value);countLinks()};
function countLinks(){const L=$('#b-links').value.split('\n').filter(l=>l.trim().startsWith('http'));const a=L.filter(l=>l.split('|').filter(x=>x.trim().startsWith('http')).length>1).length;
 $('#b-count').textContent=L.length?`· ${L.length}`+(a?` (${a} with alternatives)`:''):''}
countLinks();

let selJob=null, logHave=0, state=null;
function go(btn,err,path,body){$(err).textContent='';$(btn).disabled=true;
 api(path,body).then(r=>{selectJob(r.id);refresh()}).catch(e=>$(err).textContent=e.message==='Failed to fetch'?'Can’t reach the app – is it still running?':e.message).finally(()=>$(btn).disabled=false)}
const subOpts=()=>({subs:store.get('subs',true),sub_langs:$('#g-sublangs').value,sub_format:$('#g-subfmt').value});
// the "Download subtitles" boxes on the One video and Bulk tabs are one setting
$$('.subs-cb').forEach(cb=>{cb.checked=store.get('subs',true);cb.onchange=()=>{store.set('subs',cb.checked);$$('.subs-cb').forEach(o=>o.checked=cb.checked)}});
for(const[id,k,d]of[['#g-sublangs','sublangs',''],['#g-subfmt','subfmt','srt']]){const el=$(id);
 el.value=store.get(k,d);el.addEventListener('change',()=>store.set(k,el.value))}
$('#s-go').onclick=()=>go('#s-go','#s-err','/api/single',{...subOpts(),url:$('#s-url').value,name:$('#s-name').value,quality:$('#s-q').value,
 show:$('#s-show').checked,match:$('#s-match').value,min_length:$('#s-min').value,min_size:$('#s-minsize').value,chrome:$('#g-chrome').checked,out:outDir(),
 threads:$('#s-threads').value,limit:$('#s-limit').value});
$('#r-go').onclick=()=>go('#r-go','#r-err','/api/record',{url:$('#r-url').value,name:$('#r-name').value,chrome:$('#g-chrome').checked});
$('#b-go').onclick=()=>go('#b-go','#b-err','/api/bulk',{...subOpts(),links:$('#b-links').value,steps:$('#b-steps').value,quality:$('#b-q').value,
 show:$('#b-show').checked,match:$('#b-match').value,min_length:$('#b-min').value,min_size:$('#b-minsize').value,step_wait:$('#b-wait').value,
 speed:$('#b-speed').value,retries:$('#b-retries').value,redownload:$('#b-redl').checked,chrome:$('#g-chrome').checked,out:outDir(),
 pages:$('#b-pages').value,parallel:$('#b-par').value,threads:$('#b-threads').value,limit:$('#b-limit').value,auto_steps:$('#b-auto').checked,
 polite:$('#b-polite').checked,pause_min:$('#b-pmin').value,pause_max:$('#b-pmax').value});
// polite mode: on by default; locks the speed fields to gentle values while ticked
function applyPolite(){const on=$('#b-polite').checked;
 for(const id of['#b-pages','#b-par','#b-threads','#b-limit','#b-retries'])$(id).disabled=on;
 $('#b-pause-row').style.display=on?'':'none';
 $('#b-polite-hint').textContent=on?'One page and one video at a time, up to 4 connections and 30 Mbps, one retry round, a pause between pages on the same site, and a 10-minute break if the site starts refusing (the run stops if it keeps happening). Untick to use the settings below.'
  :'Off: the settings below are used exactly as set. Many parallel pages and connections can get you rate-limited or blocked.';
 $('#b-speed-hint').style.display=on?'none':''}
$('#b-polite').checked=store.get('polite',true);$('#b-polite').onchange=e=>{store.set('polite',e.target.checked);applyPolite()};applyPolite();
$('#b-auto').checked=store.get('auto',true);$('#b-auto').onchange=e=>store.set('auto',e.target.checked);
// remember number settings
$$('.pers').forEach(el=>{const v=store.get('f:'+el.id,null);if(v!=null)el.value=v;el.addEventListener('change',()=>store.set('f:'+el.id,el.value))});
$('#instPk').onclick=()=>act(()=>api('/api/setup',{what:'packages'}).then(r=>{selectJob(r.id);refresh()}));
$('#instBr').onclick=()=>act(()=>api('/api/setup',{what:'browser'}).then(r=>{selectJob(r.id);refresh()}));
$('#openF').onclick=()=>act(()=>api('/api/open',{out:outDir()}));
$('#clearJobs').onclick=async()=>{for(const j of state.jobs)if(j.status!=='running')await api('/api/jobs/'+j.id,null,'DELETE');
 if(selJob&&!state.jobs.find(j=>j.id===selJob&&j.status==='running'))selectJob(null);refresh()};
$('#d-stop').onclick=()=>selJob&&act(()=>api(`/api/jobs/${selJob}/stop`,{}));
$('#d-resume').onclick=()=>selJob&&act(async()=>{await api(`/api/jobs/${selJob}/resume`,{});selectJob(selJob);refresh()});
$('#resumeAll').onclick=()=>act(async()=>{const r=await api('/api/resume-all',{});if(r.ids.length)selectJob(r.ids[0]);
 toast(`Resumed ${r.ids.length} job${r.ids.length===1?'':'s'}`,true);refresh()});

function selectJob(id){selJob=id;logHave=0;$('#detailCard').style.display=id?'':'none';renderDetail(true)}
const kindName={single:'One video',record:'Recording',bulk:'Bulk',setup:'Setup'};
function statusOf(j){return j.waiting?['wait','waiting for you']:[j.status,j.status]}
const short=u=>u.replace(/^https?:\/\//,'');
const mbps=b=>{const m=b*8/1e6;return m>=100?m.toFixed(0)+' Mbps':m>=1?m.toFixed(1)+' Mbps':Math.round(b*8/1e3)+' kbps'};
const bytes=b=>b>1e9?(b/1e9).toFixed(2)+' GB':(b/1e6).toFixed(1)+' MB';
const FIN=['ok','skipped','failed'];  // 'stopped' = not finished
function bulkCounts(p){const L=p.links,c=k=>L.filter(x=>x.status===k).length;
 return{total:p.total||L.length,fin:L.filter(x=>FIN.includes(x.status)).length,ok:c('ok'),skipped:c('skipped'),failed:c('failed'),
  opening:c('opening'),downloading:c('downloading'),waiting:c('waiting'),queued:c('queued'),retrying:c('retrying')}}
function pct(j){const p=j.progress;if(j.kind==='bulk'){const L=p.links,N=p.total||L.length;if(!N)return null;
  const part=L.reduce((a,x)=>a+(FIN.includes(x.status)?1:x.status==='downloading'&&x.pct!=null?x.pct/100:0),0);return part/N*100}
 return p.pct!=null?p.pct:null}

function renderJobs(){const box=$('#jobs');box.replaceChildren();
 const intr=state.jobs.filter(j=>j.status==='interrupted'&&j.resumable);$('#jnote').style.display=intr.length?'flex':'none';
 $('#jnoteT').textContent=`${intr.length} job${intr.length===1?' was':'s were'} interrupted when the app closed. Resuming keeps what's already downloaded.`;
 if(!state.jobs.length){box.append(h('div',{class:'empty'},'No jobs yet. Start one on the left.'));return}
 for(const j of state.jobs){const[cls,txt]=statusOf(j);const pc=pct(j);
  let sub=kindName[j.kind]+' · '+ago(j.started);
  if(j.kind==='bulk'&&j.progress.links.length){const c=bulkCounts(j.progress);sub+=` · ${c.fin}/${c.total}`}
  if(j.status==='running'&&j.progress.rate)sub+=' · ↓ '+mbps(j.progress.rate);
  if(j.kind==='record')sub+=` · ${j.progress.steps.length} steps`;
  if(j.kind==='bulk'&&j.progress.links.length){const c=bulkCounts(j.progress);sub+=` · ✓${c.ok}`+(c.skipped?` ↷${c.skipped}`:'')+(c.failed?` ✕${c.failed}`:'')}
  if(j.status==='failed'&&j.progress.error)sub+=' · '+j.progress.error.slice(0,70);
  box.append(h('div',{class:'job'+(j.id===selJob?' sel':''),onclick:()=>selectJob(j.id)},
   h('div',{class:'t'},j.title),h('span',{class:'badge b-'+cls},txt),h('div',{class:'s'},sub),h('div'),
   j.status==='running'&&pc!=null?h('div',{class:'bar'},h('i',{style:`width:${pc.toFixed(1)}%`})):null))}}

let detailSig='';
function renderDetail(force){const j=state?.jobs.find(x=>x.id===selJob);if(!j)return
 const sig=JSON.stringify(j)+Math.floor(Date.now()/5000);if(!force&&sig===detailSig&&$('#dtop'))return;detailSig=sig;
 $('#d-title').textContent=j.title;$('#d-stop').style.display=j.status==='running'?'':'none';$('#d-resume').style.display=j.resumable?'':'none';
 const d=$('#detail');let log=d.querySelector('.log');
 if(force||!log){d.replaceChildren(h('div',{id:'dctl'}),h('div',{id:'dtop'}),h('div',{class:'log'}));log=d.querySelector('.log')}
 const ctl=$('#dctl'),dlj=j.kind==='bulk'||j.kind==='single';
 if(!(dlj&&j.status==='running')){ctl.replaceChildren()}
 else if(!ctl.firstChild){const inp=h('input',{type:'number',min:'0',step:'any',value:j.progress.limit?+(j.progress.limit*8/1e6).toFixed(2):0});
  const setL=v=>act(async()=>{await api(`/api/jobs/${j.id}/limit`,{mbps:v});inp.value=v;toast(v>0?`Speed limit set to ${v} Mbps`:'Speed limit removed',true)});
  inp.addEventListener('keydown',e=>{if(e.key==='Enter')setL(parseFloat(inp.value)||0)});
  ctl.append(h('div',{class:'ctl'},h('span',{},'Speed limit'),inp,h('span',{},'Mbps'),h('button',{class:'small primary',onclick:()=>setL(parseFloat(inp.value)||0)},'Apply'),
   h('button',{class:'small',onclick:()=>setL(0)},'No limit'),h('span',{class:'sp'}),h('span',{class:'hint',style:'margin:0'},'changes apply within a second')))}
 const top=$('#dtop');top.replaceChildren();const p=j.progress;
 if(j.waiting){const msg=j.kind==='record'?'Click through everything in the browser window until the real video plays. Then:'
  :'Click through the steps and ads in the browser window until the real video plays. Then:';
  top.append(h('div',{class:'wait'},h('p',{},msg),h('button',{class:'primary',onclick:()=>api(`/api/jobs/${j.id}/enter`,{})},
   j.kind==='record'?'Finish recording':'Video is playing')))}
 const kv=h('div',{class:'kv'});const add=(k,v)=>kv.append(h('div',{},h('b',{},k),v));
 add('Status',statusOf(j)[1]);add('Time',dur(j.started,j.ended));
 const dl=j.kind==='bulk'||j.kind==='single';
 if(j.kind==='bulk'&&p.links.length){const c=bulkCounts(p);add('Progress',`${c.fin} / ${c.total} links`);
  if(j.status==='running')add('Right now',`${c.opening} opening · ${c.downloading} downloading · ${c.waiting+c.queued+c.retrying} waiting`)}
 if(dl&&j.status==='running')add('Speed',mbps(p.rate));
 if(dl&&p.bytes)add('Data',bytes(p.bytes));
 if(j.kind==='single'&&p.pct!=null&&j.status==='running')add('Download',p.pct+'%');
 if(j.kind==='single')add('Streams seen',String(p.streams));
 if(p.files.length)add('Saved',String(p.files.length)+' file'+(p.files.length>1?'s':''));
 if(p.summary)add('Result',p.summary.replace('Finished: ',''));
 top.append(kv);
 if(dl){const pc=pct(j);if(pc!=null&&j.status==='running')top.append(h('div',{class:'bar',style:'margin-bottom:12px'},h('i',{style:`width:${pc}%`})))}
 if(p.error&&(j.status!=='running'||j.kind!=='bulk'))top.append(h('div',{class:'errbox'},'⚠ '+p.error+helpFor(p.error)));
 if(p.note&&j.status==='running')top.append(h('div',{class:'notebox'},p.note));
 if(j.kind==='bulk'&&p.links.length){const failed=p.links.filter(x=>x.status==='failed');
  if(j.status!=='running'&&failed.length){top.append(h('div',{class:'actions'},
   h('button',{class:'primary small',onclick:()=>act(async()=>{const req=Object.assign({},j.meta.req||{},{links:failed.map(x=>x.line||x.url).join('\n'),title:`Retry ${failed.length} failed · ${j.meta.steps}`});
    const r=await api('/api/bulk',req);selectJob(r.id);refresh()})},`Retry ${failed.length} failed`),
   h('button',{class:'small',onclick:()=>{navigator.clipboard?.writeText(failed.map(x=>x.line||x.url).join('\n'));toast('Failed links copied',true)}},'Copy failed links'),
   h('button',{class:'small',onclick:()=>{$('#b-links').value=failed.map(x=>x.line||x.url).join('\n');store.set('links',$('#b-links').value);countLinks();$$('.tab').find(t=>t.dataset.t==='bulk').click()}},'Put failed in Bulk tab')))}
  const label={ok:'done',failed:'failed',skipped:'skipped',queued:'queued',opening:'opening page',waiting:'waiting',downloading:'downloading',retrying:'retrying',stopped:'not finished'};
  const order={downloading:0,opening:1,retrying:2,waiting:3,queued:5,failed:4,ok:6,skipped:7,stopped:8};
  const rows=p.links.slice().sort((a,b)=>(order[a.status]??9)-(order[b.status]??9)||a.n-b.n);
  top.append(h('div',{class:'ltable'},h('table',{},h('tr',{},h('th',{},'#'),h('th',{},'Link'),h('th',{},'Status'),h('th',{},'Details')),
   rows.map(x=>h('tr',{},h('td',{},x.n),h('td',{class:'u',title:x.line||x.url},short(x.url)),
    h('td',{style:'white-space:nowrap'},h('span',{class:'chip c-'+x.status},label[x.status]||x.status),
     x.status==='downloading'&&x.pct!=null?h('span',{class:'pctc'},x.pct+'%'):null,
     x.nsrc>1?h('span',{class:'pctc',title:x.line},x.status==='failed'?`${x.nsrc} sources tried`:x.src>1?`via alt ${x.src-1}`:`+${x.nsrc-1} alt`):null),
    h('td',{class:'dt'},x.detail))))))}
 if(j.kind==='record'&&p.steps.length)top.append(h('ul',{class:'steps-live'},p.steps.map((s,i)=>h('li',{},`${i+1}. ${s.text||'(no text)'} `,h('span',{},`in ${s.where} · after ${s.delay}s`)))));
 if(j.status==='interrupted')top.append(h('div',{class:'notebox'},'The app was closed while this job ran. Resume continues it: finished videos are kept, and half-done ones continue from their saved pieces.'+(j.kind==='single'&&j.meta.show?' You’ll need to click through the page again.':'')));
 if(j.kind==='record'&&j.status==='done')top.append(h('p',{class:'hint',style:'margin:0 0 12px'},'Saved. Use it in the Bulk tab, or review it in Steps.'))}

function helpFor(e){e=e.toLowerCase();
 if(e.includes('browser isn')||e.includes('playwright install'))return '\n→ Use the “Install browser” button, or tick “Use my installed Chrome” in Settings.';
 if(e.includes('chrome wasn'))return '\n→ Untick “Use my installed Chrome” in Settings.';
 if(e.includes('no video stream'))return '\n→ Use “Show browser window” and let the real video start playing before finishing.';
 if(e.includes('expired')||e.includes('403'))return '\n→ Grab the video again to get a fresh link; finished pieces are kept and it resumes.';
 if(e.includes('drm'))return '\n→ This video is DRM-protected and can’t be saved.';
 if(e.includes('disk')||e.includes('folder'))return '\n→ Check the download folder in Settings and free disk space.';
 if(e.includes('short streams'))return '\n→ Only ads were caught. Let the real video play, or lower “Ignore shorter than” / “Ignore video files smaller than”.';
 return ''}
async function pollLog(){if(!selJob)return;try{const r=await api(`/api/jobs/${selJob}/log?have=${logHave}`);
 const log=$('#detail .log');if(!log)return;const stick=log.scrollTop+log.clientHeight>=log.scrollHeight-30;
 while(log.childElementCount>r.start)log.lastChild.remove();
 for(const t of r.lines){const u=t.trim().replace(/^\[\d+\/\d+\]\s*/,'');const cls=/^(ERROR|Traceback|RESULT failed)|Error:/.test(u)?'e':/^(Done:|Finished|RESULT ok|Chosen|Subtitles saved)/.test(u)?'g':/^(>>|RETRY|RESULT skipped|Warning|Resuming|Retrying)|NOT FOUND|ad\?|conversion failed|not found;/i.test(u)?'y':'';
  log.append(h('div',{class:cls},t||' '))}
 logHave=r.total;if(stick)log.scrollTop=log.scrollHeight}catch(e){}}

let stepsSig='';
function renderSteps(){const sig=JSON.stringify(state.steps)+editing;if(sig===stepsSig)return;stepsSig=sig;const sel=$('#b-steps'),cur=sel.value||store.get('steps','');sel.replaceChildren();
 if(!state.steps.length)sel.append(h('option',{value:''},'— record steps first —'));
 for(const s of state.steps)sel.append(h('option',{value:s.name},`${s.name} (${s.count} steps)`));
 if(state.steps.find(s=>s.name===cur))sel.value=cur;sel.onchange=()=>store.set('steps',sel.value);
 const list=$('#slist');list.replaceChildren();
 if(!state.steps.length){list.append(h('p',{class:'hint'},'Nothing recorded yet. Use the Record steps tab.'));$('#sedit').replaceChildren();return}
 for(const s of state.steps)list.append(h('div',{class:'it'+(s.name===editing?' sel':''),onclick:()=>editSteps(s.name)},
  h('div',{},h('b',{},s.name),h('small',{},`${s.count} steps · ${s.recorded_on}`))))}

let editing=null;
async function editSteps(name){editing=name;stepsSig='';renderSteps();const d=await api('/api/steps/'+encodeURIComponent(name));
 const steps=d.steps||[];const box=$('#sedit');
 const draw=()=>{box.replaceChildren(h('table',{},h('tr',{},h('th',{},'#'),h('th',{},'Click'),h('th',{},'Where'),h('th',{},'Wait s'),h('th')),
  steps.map((s,i)=>h('tr',{},h('td',{},i+1),h('td',{},s.text||s.selector.slice(-30)),h('td',{},s.frame?.is_top?'page':s.frame?.host),
   h('td',{},h('input',{type:'number',step:'0.5',value:s.delay,oninput:e=>s.delay=parseFloat(e.target.value)||0})),
   h('td',{},h('button',{class:'danger',onclick:()=>{steps.splice(i,1);draw()}},'✕'))))),
  h('div',{class:'row',style:'margin-top:12px'},h('button',{class:'primary',onclick:async e=>{await api('/api/steps/'+encodeURIComponent(name),{steps});
   e.target.textContent='Saved ✓';setTimeout(()=>e.target.textContent='Save changes',1200);refresh()}},'Save changes'),
   h('button',{class:'danger',onclick:async()=>{if(!confirm('Delete '+name+'?'))return;await api('/api/steps/'+encodeURIComponent(name),null,'DELETE');
    editing=null;stepsSig='';box.replaceChildren();refresh()}},'Delete')))};draw()}

let filesSig='';
function renderFiles(){const sig=JSON.stringify(state.files);if(sig===filesSig)return;filesSig=sig;const box=$('#files');box.replaceChildren();
 if(!state.files.length){box.append(h('div',{class:'empty'},'Nothing downloaded yet.'));return}
 for(const f of state.files)box.append(h('div',{class:'file'},h('div',{},f.name),h('span',{},fmtSize(f.size)+(f.subs?` · ${f.subs} subtitle${f.subs>1?'s':''}`:'')+' · '+ago(f.mtime))))}

function renderMeter(){const n=state.net||{bps:0,hist:[],bytes:0};$('#rate').textContent='↓ '+mbps(n.bps);
 $('#tot').textContent=bytes(n.bytes)+' this session';const c=$('#spark'),g=c.getContext('2d'),H=n.hist,W=c.width,Ht=c.height;
 g.clearRect(0,0,W,Ht);const mx=Math.max(...H,1);if(!H.length)return;const step=W/(H.length-1);
 g.beginPath();H.forEach((v,i)=>{const x=i*step,y=Ht-2-(v/mx)*(Ht-4);i?g.lineTo(x,y):g.moveTo(x,y)});
 g.strokeStyle='#4fd1a5';g.lineWidth=1.5;g.stroke();g.lineTo(W,Ht);g.lineTo(0,Ht);g.closePath();g.fillStyle='rgba(79,209,165,.15)';g.fill()}
const DEPS=[['scripts','Scripts','hls_download.py, stream_grab.py and bulk_grab.py next to app.py'],
 ['playwright','Playwright','drives the browser'],['browser','Browser','Chromium for Playwright (or your installed Chrome)'],
 ['cryptography','cryptography','for AES-128 encrypted streams'],['ffmpeg','ffmpeg','makes .mp4 files (without it you get .ts, which plays in VLC)',true]];
let depsSig='';
function renderDeps(){const d=state.deps,box=$('#deps');const sig=JSON.stringify(d);
 if(sig!==depsSig){depsSig=sig;const have=DEPS.filter(x=>d[x[0]]).length,reqMiss=DEPS.some(x=>!x[3]&&!d[x[0]]);
  box.replaceChildren(h('span',{class:'pill '+(reqMiss?'no':have<DEPS.length?'warn':'ok'),title:'Click to keep this open',
    onclick:e=>{e.stopPropagation();box.classList.toggle('open')}},`${reqMiss?'✕':have<DEPS.length?'!':'✓'} Dependencies ${have}/${DEPS.length}`),
   h('div',{class:'depmenu',onclick:e=>e.stopPropagation()},DEPS.map(([k,name,desc,opt])=>h('div',{class:'dep '+(d[k]?'ok':opt?'opt':'no')},
    h('i',{},d[k]?'✓':opt?'–':'✕'),h('div',{},name+(opt?' (optional)':''),h('small',{},d[k]?desc:(opt?'not installed · ':'missing · ')+desc))))))}
 const miss=[];if(!d.scripts)miss.push('put hls_download.py, stream_grab.py and bulk_grab.py next to app.py');
 if(!d.playwright||!d.cryptography)miss.push('install the Python packages');if(d.playwright&&!d.browser&&!$('#g-chrome').checked)miss.push('install the browser (or tick “Use my installed Chrome” in Settings)');
 $('#setup').style.display=miss.length?'block':'none';$('#setup').style.marginBottom=miss.length?'18px':'0';$('#setupMsg').textContent=miss.join('; ')+'.';
 $('#instPk').style.display=(!d.playwright||!d.cryptography)?'':'none';$('#instBr').style.display=(d.playwright&&!d.browser)?'':'none';
 if(!$('#g-out').value)$('#g-out').placeholder=state.default_out}

document.addEventListener('click',()=>$('#deps').classList.remove('open'));
let fails=0;
async function refresh(){let s;try{s=await api('/api/state?out='+encodeURIComponent(outDir()))}catch(e){
  if(++fails>=2)$('#banner').style.display='block';return}
 fails=0;$('#banner').style.display='none';state=s;
 for(const f of[renderMeter,renderDeps,renderJobs,renderSteps,renderFiles,renderGens,()=>renderDetail(false)]){try{f()}catch(e){console.error(e)}}}
// ---------------- Links (generator) tab
const TPL={
'Numbered episodes':`# Prints one link per episode number.
base = "https://example.com/show/episode-{}"

for ep in range(1, 11):          # episodes 1 to 10
    print(base.format(ep))
`,
'Seasons and episodes':`# season number: how many episodes it has
seasons = {1: 8, 2: 10}

for season, count in seasons.items():
    for ep in range(1, count + 1):
        print(f"https://example.com/show/season-{season}/episode-{ep}")
`,
'Collect links from a page':`# Opens a page and prints the links on it that match a pattern.
import re
import urllib.parse
import urllib.request

page = "https://example.com/show"
keep_if_contains = "/episode"     # only links containing this text

req = urllib.request.Request(page, headers={"User-Agent": "Mozilla/5.0"})
html = urllib.request.urlopen(req, timeout=30).read().decode("utf-8", "replace")

found = []
for href in re.findall(r'href=["\\']([^"\\']+)', html):
    url = urllib.parse.urljoin(page, href)
    if keep_if_contains in url and url not in found:
        found.append(url)

for url in found:
    print(url)
print(f"{len(found)} links found on {page}")   # shown as a message, not a link
`,
'Several pages of a list':`# Goes through page 1, 2, 3... of a listing and collects matching links.
import re
import urllib.parse
import urllib.request

list_page = "https://example.com/show?page={}"
keep_if_contains = "/episode"

found = []
for n in range(1, 4):                       # pages 1 to 3
    url = list_page.format(n)
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        html = urllib.request.urlopen(req, timeout=30).read().decode("utf-8", "replace")
    except Exception as e:
        print(f"page {n} failed: {e}")      # keeps going with the next page
        continue
    for href in re.findall(r'href=["\\']([^"\\']+)', html):
        link = urllib.parse.urljoin(url, href)
        if keep_if_contains in link and link not in found:
            found.append(link)

for link in found:
    print(link)
`,
'With alternative sites':`# Each line: main link | alternative | another alternative
# Alternatives are tried in order if the one before fails.
for ep in range(1, 11):
    main = f"https://site-a.example/show/episode-{ep}"
    alt1 = f"https://site-b.example/watch/show-{ep}"
    alt2 = f"https://site-c.example/show/{ep}"
    print(f"{main} | {alt1} | {alt2}")
`,
'Read from a text file':`# Reads links from a file in the app's folder.
with open("my_links.txt", encoding="utf-8") as f:
    for line in f:
        if line.strip():
            print(line.strip())
`};
const tplSel=$('#g-tpl');tplSel.append(h('option',{value:''},'— choose —'));for(const k of Object.keys(TPL))tplSel.append(h('option',{value:k},k));
tplSel.onchange=()=>{const k=tplSel.value;if(!k)return;const ed=$('#g-code');
 if(ed.value.trim()&&!confirm('Replace the current script with the template?')){tplSel.value='';return}
 ed.value=TPL[k];store.set('gencode',ed.value);tplSel.value=''};
const ed=$('#g-code');ed.value=store.get('gencode',TPL['Numbered episodes']);$('#g-name').value=store.get('genname','');
ed.addEventListener('input',()=>store.set('gencode',ed.value));$('#g-name').oninput=e=>store.set('genname',e.target.value);
ed.addEventListener('keydown',e=>{
 if(e.key==='Tab'){e.preventDefault();const a=ed.selectionStart,b=ed.selectionEnd;ed.setRangeText('    ',a,b,'end');store.set('gencode',ed.value)}
 if(e.key==='Enter'&&(e.ctrlKey||e.metaKey)){e.preventDefault();$('#g-run').click()}});
let gensSig='';
function renderGens(){const sig=JSON.stringify(state.gens);if(sig===gensSig)return;gensSig=sig;const sel=$('#g-saved');sel.replaceChildren(h('option',{value:''},state.gens.length?'— open a saved script —':'(none saved yet)'));
 for(const g of state.gens)sel.append(h('option',{value:g},g))}
$('#g-saved').onchange=e=>act(async()=>{const n=e.target.value;if(!n)return;const r=await api('/api/gens/'+encodeURIComponent(n));
 ed.value=r.code;$('#g-name').value=n;store.set('gencode',r.code);store.set('genname',n);e.target.value=''});
$('#g-save').onclick=()=>act(async()=>{const n=$('#g-name').value.trim();if(!n)throw new Error('Type a name for the script first');
 await api('/api/gens/'+encodeURIComponent(n),{code:ed.value});toast('Saved “'+n+'”',true);gensSig='';refresh()});
$('#g-del').onclick=()=>act(async()=>{const n=$('#g-name').value.trim();if(!n||!state.gens.includes(n))throw new Error('No saved script with this name');
 if(!confirm('Delete saved script “'+n+'”?'))return;await api('/api/gens/'+encodeURIComponent(n),null,'DELETE');toast('Deleted',true);gensSig='';refresh()});
let genLinks=[];
$('#g-run').onclick=async()=>{const btn=$('#g-run'),out=$('#g-out');btn.disabled=true;btn.textContent='Running…';out.replaceChildren();
 try{const r=await api('/api/generate',{code:ed.value,timeout:$('#g-timeout').value});genLinks=r.links;
  let sum=`${r.links.length} link${r.links.length===1?'':'s'} in ${r.seconds}s`+(r.dupes>0?` (${r.dupes} duplicates removed)`:'');
  const bad=r.timed_out||r.rc!==0;
  if(r.timed_out)sum+=' — stopped: took longer than the time limit';else if(r.rc!==0)sum+=' — the script stopped with an error';
  out.append(h('div',{class:'sum',style:bad?'color:var(--bad)':''},sum));
  if(r.stderr.trim())out.append(h('div',{class:'gen-list stderr'},friendlyErr(r.stderr)));
  if(r.other.length)out.append(h('div',{class:'hint',style:'margin:0 0 4px'},'Messages:'),h('div',{class:'gen-list',style:'max-height:90px;margin-bottom:8px'},r.other.join('\n')));
  if(r.links.length){out.append(h('div',{class:'gen-list'},r.links.slice(0,300).join('\n')+(r.links.length>300?`\n… and ${r.links.length-300} more`:'')),
   h('div',{class:'actions',style:'margin-top:10px'},
    h('button',{class:'primary small',onclick:()=>sendToBulk(false)},'Send to Bulk (replace)'),
    h('button',{class:'small',onclick:()=>sendToBulk(true)},'Add to Bulk list'),
    h('button',{class:'small',onclick:()=>{navigator.clipboard?.writeText(genLinks.join('\n'));toast('Copied',true)}},'Copy')))}
  else if(!bad)out.append(h('div',{class:'hint'},'No links were printed. Make sure the script uses print() on lines that start with http.'))}
 catch(e){out.append(h('div',{class:'errbox'},e.message==='Failed to fetch'?'Can’t reach the app – is it still running?':e.message))}
 finally{btn.disabled=false;btn.textContent='Run script'}};
function friendlyErr(t){const m=t.match(/line (\d+)[\s\S]*\n(\w+(?:Error|Exception)[^\n]*)\s*$/);
 return (m?`Line ${m[1]}: ${m[2]}\n\n`:'')+t.trim()}
function sendToBulk(add){const cur=$('#b-links').value.split('\n').map(x=>x.trim()).filter(Boolean);
 const list=add?[...new Set([...cur,...genLinks])]:genLinks;$('#b-links').value=list.join('\n');store.set('links',$('#b-links').value);countLinks();
 $$('.tab').find(t=>t.dataset.t==='bulk').click();toast(`${list.length} links in the Bulk list`,true)}

refresh();setInterval(refresh,1200);setInterval(pollLog,700);
</script></body></html>"""


def _on_term(*_):
    raise KeyboardInterrupt


def main():
    url = f"http://127.0.0.1:{PORT}"
    try:
        srv = ThreadingHTTPServer(("127.0.0.1", PORT), H)
    except OSError:
        print(f"Port {PORT} is busy - the app is probably already running. Opening {url}")
        print("(To use another port: set STREAM_GRABBER_PORT=8778 and start again.)")
        webbrowser.open(url)
        return
    load_jobs()
    threading.Thread(target=job_saver, daemon=True).start()
    if not IS_WIN:  # treat "kill" like Ctrl+C so running jobs are saved as resumable
        signal.signal(signal.SIGTERM, _on_term)
    print(f"Stream Grabber running at {url}  (Ctrl+C to quit)")
    waiting = sum(1 for j in JOBS.values() if j.status == "interrupted")
    if waiting:
        print(f"{waiting} unfinished job(s) from last time can be resumed in the app.")
    if not os.environ.get("STREAM_GRABBER_NO_BROWSER"):
        threading.Timer(0.8, lambda: webbrowser.open(url)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        shutdown_jobs()


if __name__ == "__main__":
    main()
