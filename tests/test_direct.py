"""Direct video files (an .mp4 an HTML5 <video> plays, no HLS) - no browser needed."""
import os
import subprocess
import sys

import pytest

import hls_download as hd
from conftest import issue_file_link

quiet = lambda *a: None  # noqa: E731
PIECE = 256 * 1024
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def get(site, headers, tmp_path, vid="1", name="v.mp4", **kw):
    kw.setdefault("log", quiet)
    kw.setdefault("piece_size", PIECE)
    return hd.download_file(issue_file_link(site, vid), str(tmp_path / name), headers, **kw)


def test_split_download_over_several_connections(site, file_headers, tmp_path):
    seen = []
    path = get(site, file_headers, tmp_path, threads=4, progress=lambda d, t: seen.append((d, t)))
    assert path.endswith("v.mp4")
    assert open(path, "rb").read() == site.expected_file("1")
    pieces = -(-site.file_size // PIECE)
    assert site.file_requests("1") == pieces + 1, "one request per piece, plus the size check"
    assert seen[-1] == (pieces, pieces)
    assert sorted(os.listdir(tmp_path)) == ["v.mp4"], "no leftover temporary files"


def test_extension_follows_the_real_file_type(site, file_headers, tmp_path):
    site.file_type = "video/webm"
    path = get(site, file_headers, tmp_path, name="v.mp4")
    assert path.endswith("v.webm") and open(path, "rb").read() == site.expected_file("1")


def test_server_without_byte_ranges_uses_one_connection(site, file_headers, tmp_path):
    site.ranges = False
    log = []
    path = get(site, file_headers, tmp_path, log=log.append)
    assert open(path, "rb").read() == site.expected_file("1")
    assert any("1 connection" in line for line in log)


def test_expired_link_keeps_pieces_and_resumes(site, file_headers, tmp_path):
    big = 1024 * 1024                     # 3 pieces
    site.expire_after = {"1": 2}          # the size check + 1 piece, then 403
    with pytest.raises(hd.SegmentsError, match="expired"):
        get(site, file_headers, tmp_path, threads=1, retries=2, piece_size=big)
    saved = [p for p in os.listdir(tmp_path / "v.mp4.parts") if p.isdigit()]
    assert len(saved) == 1
    before = site.file_requests("1")
    site.expire_after = {}
    log = []
    path = get(site, file_headers, tmp_path, retries=2, log=log.append, piece_size=big)   # fresh link
    assert open(path, "rb").read() == site.expected_file("1")
    assert site.file_requests("1") - before == 2 + 1, "only the 2 missing pieces (+ the size check)"
    assert any("Resuming: 1 of 3" in line for line in log)


def test_error_page_instead_of_video_is_retried(site, file_headers, tmp_path):
    site.file_html_once = True
    path = get(site, file_headers, tmp_path, threads=2)
    assert open(path, "rb").read() == site.expected_file("1")


def test_missing_referer_is_refused(site, tmp_path):
    with pytest.raises(hd.PlaylistError, match="could not read the video file"):
        get(site, hd.make_headers(), tmp_path, retries=2)


def test_playlist_given_as_file_is_refused(site, player_headers, tmp_path):
    from conftest import issue_token
    with pytest.raises(hd.PlaylistError, match="HLS playlist"):
        hd.download_file(issue_token(site, "1"), str(tmp_path / "v.mp4"), player_headers, log=quiet)


def test_server_ignoring_range_mid_download_is_caught(site, file_headers, tmp_path):
    url = issue_file_link(site, "1")
    site.ranges = False
    with pytest.raises(hd.FetchError, match="ignored the byte range"):
        hd.fetch(url, file_headers, rng=(1000, 1999))


def test_cli_detects_video_files_by_extension(site, tmp_path):
    out = tmp_path / "cli.mp4"
    r = subprocess.run([sys.executable, os.path.join(ROOT, "hls_download.py"), issue_file_link(site, "1"),
                        "-o", str(out), "--referer", f"{site.player_base()}/fplayer/1"],
                       capture_output=True, text=True)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "Direct video file" in r.stdout and out.read_bytes() == site.expected_file("1")


# ---------------------------------------------------------------- choosing the real video
pytest.importorskip("playwright")
import stream_grab as sg  # noqa: E402

MB = hd.MB


def cand(kind, dur=0, size=0, height=0, url="u"):
    return {"kind": kind, "dur": dur, "size": size, "height": height, "url": url}


def test_pick_best_prefers_known_length():
    ad_hls, ep_file = cand("hls", dur=30, height=720), cand("file", dur=1500, size=200 * MB)
    assert sg.pick_best([ad_hls, ep_file], 90, 20 * MB) is ep_file
    # a big ad file of known short length loses to a small episode of known length
    big_ad, small_ep = cand("file", dur=20, size=90 * MB), cand("file", dur=1400, size=50 * MB)
    assert sg.pick_best([big_ad, small_ep], 90, 20 * MB) is small_ep


def test_pick_best_falls_back_to_size_when_length_is_unknown():
    ad, ep = cand("file", size=5 * MB), cand("file", size=300 * MB)
    assert sg.pick_best([ad, ep], 90, 20 * MB) is ep
    assert sg.pick_best([ad], 90, 20 * MB) is None, "small files of unknown length are ads"
    assert sg.pick_best([cand("hls", dur=30)], 90, 20 * MB) is None


def test_pick_best_same_length_prefers_master_playlist():
    master, variant = cand("hls", dur=600, height=1080), cand("hls", dur=600.5)
    assert sg.pick_best([variant, master], 90, 0) is master


class Req:
    def __init__(self, url, rtype):
        self.url, self.resource_type = url, rtype


@pytest.mark.parametrize("url,rtype,kind", [
    ("https://x/v/master.m3u8?t=1", "xhr", "hls"),
    ("https://video.site/ep1.mp4?t=1", "media", "file"),
    ("https://video.site/stream.php?id=5", "media", "file"),   # a <video> src without an extension
    ("https://video.site/ep1.mp4", "document", "file"),
    ("https://cdn/seg-12.mp4", "xhr", None),                    # a piece fetched by an HLS/DASH player
    ("https://cdn/seg-12.m4s", "media", None),
    ("https://x/song.mp3", "media", None),
    ("https://x/subs/en.vtt", "media", None),
    ("https://x/app.js", "script", None),
    ("blob:https://x/123", "media", None),
])
def test_stream_kind(url, rtype, kind):
    assert sg.stream_kind(Req(url, rtype)) == kind
