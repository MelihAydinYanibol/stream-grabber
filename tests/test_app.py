"""The app's HTTP API and its saved job list (no browser needed)."""
import json
import os
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class App:
    """Runs app.py in its own process with its own data folder."""

    def __init__(self, data_dir):
        self.data = str(data_dir)
        self.port = free_port()
        self.proc = None

    def start(self):
        env = dict(os.environ, STREAM_GRABBER_DIR=self.data, STREAM_GRABBER_PORT=str(self.port),
                   STREAM_GRABBER_NO_BROWSER="1", PYTHONUNBUFFERED="1")
        self.proc = subprocess.Popen([sys.executable, os.path.join(ROOT, "app.py")], env=env,
                                     stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        for _ in range(100):
            try:
                self.get("/api/state")
                return self
            except Exception:
                time.sleep(0.1)
        raise RuntimeError("the app did not start: " + self.proc.stdout.read(4000).decode())

    def stop(self):
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(10)
            except subprocess.TimeoutExpired:
                self.proc.kill()
        return self.proc.stdout.read().decode("utf-8", "replace") if self.proc else ""

    def call(self, path, body=None, method=None, headers=None):
        h = {"X-App": "1", "Content-Type": "application/json"}
        h.update(headers or {})
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}", headers=h, method=method,
                                     data=json.dumps(body).encode() if body is not None else None)
        with urllib.request.urlopen(req, timeout=10) as r:
            return json.loads(r.read())

    def get(self, path):
        return self.call(path)

    def post(self, path, body):
        return self.call(path, body)

    def job(self, jid):
        return next(j for j in self.get("/api/state")["jobs"] if j["id"] == jid)

    def wait(self, jid, cond, timeout=180):
        end = time.time() + timeout
        while time.time() < end:
            j = self.job(jid)
            if cond(j):
                return j
            time.sleep(0.5)
        raise AssertionError(f"timed out; last state: {json.dumps(j)[:1500]}")


@pytest.fixture
def app(tmp_path):
    a = App(tmp_path / "data").start()
    yield a
    a.stop()


def test_state_and_guards(app):
    s = app.get("/api/state")
    assert s["jobs"] == [] and s["deps"]["scripts"]
    with pytest.raises(urllib.error.HTTPError) as e:   # other web pages can't drive the app
        app.call("/api/bulk", {"links": "https://x"}, headers={"X-App": "0"})
    assert e.value.code == 403
    with pytest.raises(urllib.error.HTTPError) as e:   # DNS-rebinding protection
        app.call("/api/state", headers={"Host": "evil.example"})
    assert e.value.code == 403


def test_bulk_validation(app):
    with pytest.raises(urllib.error.HTTPError) as e:
        app.post("/api/bulk", {"links": "no links here", "steps": "x"})
    assert e.value.code == 400 and "link" in json.loads(e.value.read())["error"]
    with pytest.raises(urllib.error.HTTPError) as e:
        app.post("/api/bulk", {"links": "https://a/1", "steps": "missing"})
    assert "steps" in json.loads(e.value.read())["error"]


def bulk_cmd(app, **body):
    """Start a bulk job (it never gets to open a page) and return its command line."""
    steps = os.path.join(app.data, "steps")
    os.makedirs(steps, exist_ok=True)
    with open(os.path.join(steps, "s.json"), "w") as f:
        json.dump({"recorded_on": "https://site.example/1", "steps": []}, f)
    jid = app.post("/api/bulk", dict({"links": "https://site.example/1", "steps": "s"}, **body))["id"]
    app.post(f"/api/jobs/{jid}/stop", {})
    app.wait(jid, lambda j: j["status"] != "running", timeout=30)
    path = os.path.join(app.data, ".jobs", jid + ".job.json")
    for _ in range(50):                      # saved when the job ends
        if os.path.exists(path):
            break
        time.sleep(0.1)
    with open(path) as f:
        return json.load(f)["cmd"]


def test_bulk_is_polite_by_default(app):
    cmd = bulk_cmd(app)
    assert "--polite" in cmd and cmd[cmd.index("--pause") + 1] == "8-25"
    cmd = bulk_cmd(app, pause_min=30, pause_max=10)          # range is put in order
    assert cmd[cmd.index("--pause") + 1] == "30-30"
    cmd = bulk_cmd(app, polite=False)
    assert "--no-polite" in cmd and "--pause" not in cmd


def test_link_generator(app):
    r = app.post("/api/generate", {"code": "for i in range(3):\n    print(f'https://x/{i}')\nprint('https://x/0')\nprint('hi')"})
    assert r["links"] == ["https://x/0", "https://x/1", "https://x/2"] and r["dupes"] == 1 and r["other"] == ["hi"]
    r = app.post("/api/generate", {"code": "print('https://x/1')\n1/0"})
    assert r["links"] == ["https://x/1"] and "ZeroDivisionError" in r["stderr"]
    r = app.post("/api/generate", {"code": "import time\nprint('https://x/1', flush=True)\ntime.sleep(30)", "timeout": 1})
    assert r["timed_out"]


# ---------------------------------------------------------------- saved jobs
def saved_job(data, jid, **over):
    d = {"v": 1, "id": jid, "kind": "bulk", "title": "Old run",
         "cmd": [sys.executable, "-u", os.path.join(ROOT, "bulk_grab.py"), "run",
                 os.path.join(data, ".jobs", jid + ".txt"), os.path.join(data, "steps", "s.json"), "-o", "x"],
         "meta": {"steps": "s", "req": {}}, "status": "running", "started": time.time() - 60, "ended": None,
         "p": {"bytes": 5_000_000, "summary": "", "error": ""},
         "lmap": [{"n": 1, "url": "https://a/1", "status": "ok", "detail": "a.mp4", "pct": None},
                  {"n": 2, "url": "https://a/2", "status": "downloading", "detail": "", "pct": 40}],
         "lines": ["[1/2] RESULT ok: a.mp4"], "bytes_base": 0}
    d.update(over)
    os.makedirs(os.path.join(data, ".jobs"), exist_ok=True)
    with open(os.path.join(data, ".jobs", jid + ".job.json"), "w") as f:
        json.dump(d, f)
    return d


def test_jobs_survive_a_restart(tmp_path):
    data = str(tmp_path / "data")
    saved_job(data, "aaaa1111")                                # was running when the app died
    saved_job(data, "bbbb2222", status="done", title="Finished one")
    a = App(data).start()
    try:
        jobs = {j["id"]: j for j in a.get("/api/state")["jobs"]}
        assert set(jobs) == {"aaaa1111", "bbbb2222"}
        j = jobs["aaaa1111"]
        assert j["status"] == "interrupted"
        assert [l["status"] for l in j["progress"]["links"]] == ["ok", "stopped"]
        assert not j["resumable"], "its link list file is missing, so it can't be resumed"
        assert jobs["bbbb2222"]["status"] == "done" and not jobs["bbbb2222"]["resumable"]
        assert a.get("/api/state")["net"]["bytes"] == 0, "old jobs don't count as data used this session"
        with pytest.raises(urllib.error.HTTPError) as e:
            a.post("/api/jobs/aaaa1111/resume", {})
        assert "link list" in json.loads(e.value.read())["error"]
        a.call("/api/jobs/bbbb2222", method="DELETE")
        assert not os.path.exists(os.path.join(data, ".jobs", "bbbb2222.job.json"))
    finally:
        a.stop()
    with open(os.path.join(data, ".jobs", "aaaa1111.job.json")) as f:
        assert json.load(f)["status"] == "interrupted"


def test_unreadable_saved_job_is_skipped(tmp_path):
    data = tmp_path / "data"
    (data / ".jobs").mkdir(parents=True)
    (data / ".jobs" / "broken.job.json").write_text("{not json")
    a = App(data).start()
    try:
        assert a.get("/api/state")["jobs"] == []
    finally:
        out = a.stop()
    assert "unreadable saved job" in out
