"""Downloader tests against the fake site (no browser needed)."""
import os
import threading
import time

import pytest

import hls_download as hd
from conftest import issue_token

quiet = lambda *a: None  # noqa: E731


def dl(site, headers, tmp_path, vid="1", **kw):
    kw.setdefault("log", quiet)
    kw.setdefault("subs", False)
    out = str(tmp_path / f"video{vid}.ts")
    return hd.download(issue_token(site, vid), out, headers, **kw)


def test_downloads_and_joins_pieces(site, player_headers, tmp_path):
    path = dl(site, player_headers, tmp_path, quality="720")
    assert open(path, "rb").read() == site.expected("1", "720")
    assert not os.path.exists(path + ".parts"), "temporary pieces should be removed"


@pytest.mark.parametrize("quality,expect", [("best", "720"), ("worst", "360"), ("480", "360"), ("1080", "720")])
def test_quality_choice(site, player_headers, tmp_path, quality, expect):
    path = dl(site, player_headers, tmp_path, quality=quality)
    assert open(path, "rb").read() == site.expected("1", expect)


def test_aes128_is_decrypted(site, player_headers, tmp_path):
    pytest.importorskip("cryptography")
    site.encrypt = True
    path = dl(site, player_headers, tmp_path)
    assert open(path, "rb").read() == site.expected("1")


def test_drm_is_refused(site, player_headers, tmp_path):
    site.drm = True
    with pytest.raises(hd.UnsupportedError, match="DRM"):
        dl(site, player_headers, tmp_path)


def test_missing_referer_is_refused(site, tmp_path):
    with pytest.raises(hd.PlaylistError):
        dl(site, hd.make_headers(), tmp_path, retries=3)


def test_busy_server_is_retried(site, player_headers, tmp_path):
    site.fail_first = {1: 2, 4: 1}       # 503 twice for piece 1, once for piece 4
    path = dl(site, player_headers, tmp_path)
    assert open(path, "rb").read() == site.expected("1")
    assert site.counts["/hls/1/720/1.ts"] == 3


def test_html_error_page_is_not_saved_as_video(site, player_headers, tmp_path):
    site.html_once = {2}
    path = dl(site, player_headers, tmp_path)
    assert open(path, "rb").read() == site.expected("1")
    assert site.counts["/hls/1/720/2.ts"] == 2


def test_expired_link_keeps_pieces_and_resumes(site, player_headers, tmp_path):
    site.expire_after = {"1": 3}
    out = str(tmp_path / "video1.ts")
    with pytest.raises(hd.SegmentsError, match="expired"):
        hd.download(issue_token(site, "1"), out, player_headers, threads=1, retries=2, log=quiet, subs=False)
    parts = os.listdir(out + ".parts")
    assert len([p for p in parts if p.isdigit()]) == 3
    before = site.piece_requests("1")
    log = []
    path = hd.download(issue_token(site, "1"), out, player_headers, retries=2, log=log.append, subs=False)
    assert open(path, "rb").read() == site.expected("1")
    assert site.piece_requests("1") - before == 3, "only the missing pieces should be fetched again"
    assert any("Resuming: 3 of 6" in line for line in log)


def test_cancel_stops_and_keeps_progress(site, player_headers, tmp_path):
    site.seg_delay = 0.3
    cancel = threading.Event()

    def progress(done, total):
        if done >= 1:
            cancel.set()        # stop as soon as the first piece is saved
    with pytest.raises(hd.Cancelled):
        dl(site, player_headers, tmp_path, threads=2, cancel=cancel, progress=progress)
    parts = os.listdir(str(tmp_path / "video1.ts.parts"))
    assert 1 <= len([p for p in parts if p.isdigit()]) < 6


def test_progress_callback(site, player_headers, tmp_path):
    seen = []
    dl(site, player_headers, tmp_path, progress=lambda d, t: seen.append((d, t)))
    assert seen[0] == (0, 6) and seen[-1] == (6, 6)


def test_mp4_output_without_ffmpeg_falls_back_to_ts(site, player_headers, tmp_path, monkeypatch):
    monkeypatch.setattr(hd.shutil, "which", lambda name: None)
    out = str(tmp_path / "v.mp4")
    path = hd.download(issue_token(site, "1"), out, player_headers, log=quiet, subs=False)
    assert path.endswith("v.ts") and open(path, "rb").read() == site.expected("1")


def test_bandwidth_limit():
    bw = hd.Bandwidth(hd.Bandwidth.mbps_to_bytes(2))      # 2 Mbps = 250 kB/s
    t0 = time.monotonic()
    for _ in range(8):                                    # 512 kB
        bw.consume(64 * 1024)
    took = time.monotonic() - t0
    assert 1.3 < took < 2.8, took
    bw.set_limit_mbps(0)
    t0 = time.monotonic()
    bw.consume(10_000_000)
    assert time.monotonic() - t0 < 0.1


def test_parse_attrs_handles_quoted_commas():
    a = hd.parse_attrs('BANDWIDTH=1,CODECS="avc1.4d,mp4a",NAME="A, B",X=y')
    assert a == {"BANDWIDTH": "1", "CODECS": "avc1.4d,mp4a", "NAME": "A, B", "X": "y"}


def test_cli_exit_codes(site, tmp_path):
    import subprocess
    import sys
    script = os.path.join(os.path.dirname(os.path.dirname(__file__)), "hls_download.py")
    url = issue_token(site, "1")
    ok = subprocess.run([sys.executable, script, url, "-o", str(tmp_path / "a.ts"),
                         "--referer", f"{site.player_base()}/embed/1", "--no-subs"], capture_output=True, text=True)
    assert ok.returncode == 0, ok.stdout + ok.stderr
    site.drm = True
    drm = subprocess.run([sys.executable, script, issue_token(site, "1"), "-o", str(tmp_path / "b.ts"),
                          "--referer", f"{site.player_base()}/embed/1"], capture_output=True, text=True)
    assert drm.returncode == 4 and "DRM" in drm.stdout
