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


# ---------------------------------------------------------------- direct video files (custom HTML5 player)
def test_custom_html5_player_file_is_found_by_size(site, tmp_path):
    out = str(tmp_path / "video.mp4")
    rc, log = run("stream_grab.py", site.page("4", "file"), "-o", out, "--min-size", "1", *FAST)
    assert rc == 0, log
    assert "(direct video file)" in log and "<- ad?" in log, log
    assert open(out, "rb").read() == site.expected_file("4")
    assert site.file_requests("4") >= 2, "the page's own <video> and the download both fetched it"


def make_video(path, seconds, source):
    subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-f", "lavfi", "-i", source, "-t", str(seconds),
                    "-c:v", "mpeg4", "-q:v", "2", "-f", "mp4", str(path)], check=True)
    return path.read_bytes()


@pytest.mark.skipif(not __import__("shutil").which("ffmpeg"), reason="needs ffmpeg to make real video files")
def test_custom_html5_player_file_is_found_by_length(site, tmp_path):
    # the ad is BIGGER than the episode, so only its length tells them apart
    site.real_files = {"ad": make_video(tmp_path / "ad.mp4", 6, "nullsrc=s=320x180:r=25,geq=random(1)*255:128:128"),
                       "5": make_video(tmp_path / "ep.mp4", 120, "color=c=black:s=64x36:r=1")}
    assert len(site.real_files["ad"]) > len(site.real_files["5"])
    out = tmp_path / "dl" / "video.mp4"
    rc, log = run("stream_grab.py", site.page("5", "file"), "-o", str(out), "--min-size", "0", *FAST)
    assert rc == 0, log
    assert "0:02:00" in log and out.read_bytes() == site.real_files["5"], log


def test_bulk_with_direct_video_files(site, tmp_path):
    steps = tmp_path / "none.json"
    steps.write_text(json.dumps({"recorded_on": site.page("1", "file"), "steps": []}))
    links = tmp_path / "links.txt"
    links.write_text(site.page("6", "file") + "\n" + site.page("7", "file") + "\n")
    out = tmp_path / "out"
    rc, log = run("bulk_grab.py", "run", str(links), str(steps), "-o", str(out), "--min-size", "1",
                  "--pages", "2", "--parallel", "2", *FAST)
    assert rc == 0, log
    for n, vid in ((1, "6"), (2, "7")):
        f = out / f"00{n} - Fake Show - Episode {vid}.mp4"
        assert f.read_bytes() == site.expected_file(vid), log
    assert "video file found" in log


def test_picky_file_server_with_wrong_content_type(site, tmp_path):
    # like a site whose video server checks the browser's headers and sends text/plain
    site.file_needs_browser_headers = True
    site.file_type = "text/plain"
    out = str(tmp_path / "video.mp4")
    rc, log = run("stream_grab.py", site.page("8", "file"), "-o", out, "--min-size", "1", *FAST)
    assert rc == 0, log
    assert open(out, "rb").read() == site.expected_file("8")


def test_bulk_gets_a_fresh_link_when_the_site_plays_one_video_at_a_time(site, tmp_path):
    # opening the next page cancels the link being downloaded (like a real site): the download
    # gets a fresh link and goes on from its saved pieces, and later pages wait their turn
    site.one_file_link = True
    site.file_size = 8_000_000
    site.range_cap = 500_000        # many small requests, like the real site's 2 MB answers
    steps = tmp_path / "none.json"
    steps.write_text(json.dumps({"recorded_on": site.page("1", "file"), "steps": []}))
    links = tmp_path / "links.txt"
    links.write_text("".join(site.page(v, "file") + "\n" for v in ("11", "12", "13")))
    out = tmp_path / "out"
    rc, log = run("bulk_grab.py", "run", str(links), str(steps), "-o", str(out), "--min-size", "1",
                  "--threads", "2", "--limit", "8", "--pause", "1-2", *FAST,  # polite mode, as used there
                  timeout=400)
    assert rc == 0, log
    for n, vid in ((1, "11"), (2, "12"), (3, "13")):
        f = out / f"00{n} - Fake Show - Episode {vid}.mp4"
        assert f.read_bytes() == site.expected_file(vid), log
    assert "getting a fresh one from the page" in log, log
    assert "RETRY" not in log, log
