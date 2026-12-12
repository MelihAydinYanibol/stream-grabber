"""End-to-end tests with a real (headless) browser against the fake site.

They are skipped when Playwright or its browser isn't installed.
"""
import glob
import json
import os
import subprocess
import sys
import time

import pytest

from test_app import App

pytestmark = [pytest.mark.browser,
              pytest.mark.skipif(sys.platform == "win32", reason="end-to-end tests run on Linux/macOS")]
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FAST = ["--settle", "3", "--timeout", "40", "--min-length", "60"]


def run(script, *args, timeout=300):
    r = subprocess.run([sys.executable, os.path.join(ROOT, script), *args], capture_output=True, text=True,
                       timeout=timeout, stdin=subprocess.DEVNULL)
    return r.returncode, r.stdout + r.stderr


def one(pattern):
    files = glob.glob(pattern)
    assert len(files) == 1, (pattern, files)
    return files[0]


def test_single_page_skips_the_ad_and_saves_subtitles(site, tmp_path):
    out = str(tmp_path / "video.ts")
    rc, log = run("stream_grab.py", site.page("1"), "-o", out, "--quality", "720", *FAST)
    assert rc == 0, log
    assert "<- ad?" in log, "the short ad stream should be listed as an ad"
    assert open(out, "rb").read() == site.expected("1", "720")
    # playlist tracks are saved; the page's own copy of the English track and the
    # seek-bar thumbnails file are not
    assert sorted(os.listdir(tmp_path)) == ["video.en.srt", "video.tr.srt", "video.ts"], log
    assert site.counts["/page-subs/thumbs.vtt"] >= 1


def test_single_page_no_stream(site, tmp_path):
    site.dead = {"9"}
    rc, log = run("stream_grab.py", site.page("9"), "-o", str(tmp_path / "v.ts"), "--settle", "2", "--timeout", "6")
    assert rc == 7 and "no video stream" in log


def record_steps(site, path):
    import bulk_grab as bg

    def drive(page):
        page.wait_for_timeout(500)
        page.click("text=Devam")
        page.wait_for_timeout(800)
        fr = page.frame_locator("iframe")
        fr.locator("text=Server 2").click()
        page.wait_for_timeout(500)
        fr.locator("#p").click()
        page.wait_for_timeout(500)

    bg.record(site.page("1", "steps"), str(path), driver=drive)
    with open(path) as f:
        return json.load(f)["steps"]


def test_record_and_replay_with_alternatives_expiry_and_skips(site, tmp_path):
    steps_file = tmp_path / "steps.json"
    steps = record_steps(site, steps_file)
    assert [s["text"] for s in steps] == ["Devam", "Server 2", "play"]
    assert steps[0]["frame"]["is_top"] and not steps[1]["frame"]["is_top"]

    site.dead = {"dead1", "dead2", "dead3"}
    site.expire_after = {"3": 3}          # link 3 expires after 3 pieces: needs a fresh page visit
    links = tmp_path / "links.txt"
    links.write_text("\n".join([
        site.page("1", "steps"),
        site.page("dead1", "steps") + " | " + site.page("2", "steps"),   # dead main, working alternative
        site.page("3", "steps"),
        site.page("dead2", "steps") + " | " + site.page("dead3", "steps"),   # nothing works
    ]) + "\n")
    out = tmp_path / "out"
    args = ["run", str(links), str(steps_file), "-o", str(out), "--quality", "720", "--pages", "2",
            "--parallel", "2", "--retries", "2", "--no-polite", *FAST]
    rc, log = run("bulk_grab.py", *args)
    assert rc == 0, log

    report = {r["n"]: r for r in json.load(open(out / "report.json"))}
    assert [report[n]["status"] for n in (1, 2, 3, 4)] == ["ok", "ok", "ok", "failed"], log
    assert report[2]["source"] == site.page("2", "steps")
    assert "all 2 sources failed" in report[4]["detail"]
    for n, vid in ((1, "1"), (2, "2"), (3, "3")):
        video = one(str(out / f"00{n} - Fake Show - Episode {vid}.ts"))
        assert open(video, "rb").read() == site.expected(vid), f"link {n}"
        assert os.path.exists(video[:-3] + ".en.srt")
    assert "expired" in log and "Resuming: 3 of 6" in log
    failed = (out / "failed.txt").read_text()
    assert failed.startswith(site.page("dead2", "steps") + " | " + site.page("dead3", "steps"))

    # a second run only retries what's missing
    rc, log = run("bulk_grab.py", *args)
    assert "Finished: 0 downloaded, 3 skipped, 1 failed" in log, log


def test_polite_mode_is_on_by_default(site, tmp_path):
    steps_file = tmp_path / "steps.json"
    record_steps(site, steps_file)
    links = tmp_path / "links.txt"
    links.write_text(site.page("1", "steps") + "\n" + site.page("2", "steps") + "\n")
    out = tmp_path / "out"
    rc, log = run("bulk_grab.py", "run", str(links), str(steps_file), "-o", str(out), "--quality", "720",
                  "--pages", "3", "--parallel", "3", "--pause", "2-3", *FAST)
    assert rc == 0, log
    assert "Polite mode:" in log and "pages 3 -> 1" in log, log
    assert "pages at once: 1 | videos at once: 1" in log
    assert "before opening the next page" in log, "the second page should wait for its turn"
    report = json.load(open(out / "report.json"))
    assert [r["status"] for r in report] == ["ok", "ok"], log


def test_app_job_is_resumed_after_the_app_closes(site, tmp_path):
    data = tmp_path / "data"
    (data / "steps").mkdir(parents=True)
    (data / "steps" / "auto.json").write_text(json.dumps({"recorded_on": site.page("1"), "steps": []}))
    site.seg_delay = 0.8                    # slow enough to close the app mid-download
    app = App(data).start()
    out = str(tmp_path / "dl")
    links = "\n".join(site.page(v) for v in ("1", "2", "3"))
    jid = app.post("/api/bulk", {"links": links, "steps": "auto", "quality": "720", "out": out, "pages": 1,
                                 "parallel": 1, "threads": 1, "settle": 3, "timeout": 40, "min_length": 60,
                                 "sub_langs": "en"})["id"]
    app.wait(jid, lambda j: any(l["status"] == "ok" for l in j["progress"]["links"])
             and any(l["status"] == "downloading" and (l["pct"] or 0) > 0 for l in j["progress"]["links"]))
    app.stop()                              # like closing the app window / Ctrl+C

    app = App(data).start()
    try:
        j = app.job(jid)
        assert j["status"] == "interrupted" and j["resumable"], j
        before = sum(site.piece_requests(v) for v in ("1", "2", "3"))
        assert app.post("/api/resume-all", {})["ids"] == [jid]
        j = app.wait(jid, lambda j: j["status"] != "running")
        assert j["status"] == "done", json.dumps(j)[:2000]
        assert [l["status"] for l in j["progress"]["links"]] == ["ok", "ok", "ok"]
        assert j["progress"]["bytes"] > 0
        for v in ("1", "2", "3"):
            video = one(os.path.join(out, f"00{v} - Fake Show - Episode {v}.ts"))
            assert open(video, "rb").read() == site.expected(v)
            assert sorted(os.path.basename(p) for p in glob.glob(video[:-3] + ".*.srt")) == \
                [os.path.basename(video[:-3]) + ".en.srt"], "only the chosen language"
        fetched = sum(site.piece_requests(v) for v in ("1", "2", "3")) - before
        assert fetched <= 18 - 6 - 1, "finished videos and saved pieces must not be downloaded again"
        files = app.get("/api/state?out=" + out)["files"]
        assert {f["subs"] for f in files} == {1}
    finally:
        app.stop()
