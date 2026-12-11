"""Subtitle tests: playlist subtitle tracks, files the page loads itself, conversion."""
import os

import hls_download as hd
from conftest import issue_token
from fakesite import EN_PIECES, THUMBS

quiet = lambda *a: None  # noqa: E731

EXPECTED_EN_SRT = """1
00:00:01,000 --> 00:00:04,000
Hello <i>there</i>

2
00:00:28,000 --> 00:00:32,500
This line spans two pieces

3
00:00:40,000 --> 00:00:42,000
Second line

4
00:01:02,500 --> 00:01:05,000
Third line
"""


def read(path):
    with open(path, encoding="utf-8") as f:
        return f.read()


def test_saves_playlist_subtitles_next_to_video(site, player_headers, tmp_path):
    log = []
    out = hd.download(issue_token(site, "1"), str(tmp_path / "Ep 1.ts"), player_headers, log=log.append)
    files = sorted(os.listdir(tmp_path))
    assert files == ["Ep 1.en.srt", "Ep 1.tr.srt", "Ep 1.ts"], files   # 'de' is in another group
    assert read(tmp_path / "Ep 1.en.srt") == EXPECTED_EN_SRT
    assert "Merhaba" in read(tmp_path / "Ep 1.tr.srt")
    assert open(out, "rb").read() == site.expected("1")
    assert any(line.startswith("Subtitles saved:") for line in log)


def test_language_filter_and_vtt_format(site, player_headers, tmp_path):
    hd.download(issue_token(site, "1"), str(tmp_path / "v.ts"), player_headers, log=quiet,
                sub_langs=["tr"], sub_format="vtt")
    assert sorted(os.listdir(tmp_path)) == ["v.tr.vtt", "v.ts"]
    assert read(tmp_path / "v.tr.vtt").startswith("WEBVTT")


def test_no_subs(site, player_headers, tmp_path):
    hd.download(issue_token(site, "1"), str(tmp_path / "v.ts"), player_headers, log=quiet, subs=False)
    assert os.listdir(tmp_path) == ["v.ts"]


def test_page_subtitles_thumbnails_and_duplicates(site, player_headers, tmp_path):
    base = f"http://127.0.0.1:{site.port}/page-subs/"
    site.subtitles = False   # only the files the page loaded
    hd.download(issue_token(site, "1"), str(tmp_path / "v.ts"), player_headers, log=quiet,
                page_subs=[base + "eng.vtt", base + "thumbs.vtt", base + "eng.vtt"])
    assert sorted(os.listdir(tmp_path)) == ["v.eng.srt", "v.ts"]
    assert read(tmp_path / "v.eng.srt") == EXPECTED_EN_SRT


def test_page_subtitle_same_as_playlist_track_is_saved_once(site, player_headers, tmp_path):
    hd.download(issue_token(site, "1"), str(tmp_path / "v.ts"), player_headers, log=quiet,
                page_subs=[f"http://127.0.0.1:{site.port}/page-subs/eng.vtt"])
    assert sorted(os.listdir(tmp_path)) == ["v.en.srt", "v.tr.srt", "v.ts"]


def test_many_page_subtitle_files_are_treated_as_pieces(site, player_headers, tmp_path):
    site.subtitles = False
    pieces = [f"http://127.0.0.1:{site.port}/page-subs/eng.vtt?p={i}" for i in range(12)]
    log = []
    hd.download(issue_token(site, "1"), str(tmp_path / "v.ts"), player_headers, log=log.append, page_subs=pieces)
    assert os.listdir(tmp_path) == ["v.ts"]
    assert any("ignoring 12 subtitle pieces" in line for line in log)


def test_broken_subtitle_never_fails_the_video(site, player_headers, tmp_path):
    log = []
    out = hd.download(issue_token(site, "1"), str(tmp_path / "v.ts"), player_headers, log=log.append,
                      page_subs=[f"http://127.0.0.1:{site.port}/page-subs/missing.vtt"])
    assert open(out, "rb").read() == site.expected("1")
    assert any("could not be saved" in line for line in log)


# ---------------------------------------------------------------- pure functions
def test_merge_drops_repeated_cues_and_headers():
    cues = hd.merge_cues(EN_PIECES)
    assert [c[1] for c in cues] == ["Hello <i>there</i>", "This line spans two pieces",
                                    "<c.yellow>Second</c> line", "<v Bob>Third</v> line"]


def test_srt_conversion_cleans_tags_and_times():
    srt = hd.to_srt([("00:01.5 --> 1:02:03.25 line:0", "<v Ann>Hi</v> <b>you</b><00:00:01.000>")])
    assert srt == "1\n00:00:01,500 --> 01:02:03,250\nHi <b>you</b>\n"


def test_srt_input_is_understood():
    srt = "1\n00:00:01,000 --> 00:00:02,000\nOne\n\n2\n00:00:03,000 --> 00:00:04,000\nTwo\n"
    cues = hd.merge_cues([srt])
    assert len(cues) == 2
    assert hd.to_vtt(cues).startswith("WEBVTT\n\n00:00:01.000 --> 00:00:02.000\nOne")


def test_thumbnail_track_detection():
    assert hd.is_thumbnail_track(THUMBS)
    assert not hd.is_thumbnail_track(EN_PIECES[0])


def test_labels():
    assert hd.track_label({"lang": "en", "name": "English"}) == "en"
    assert hd.track_label({"lang": "", "name": "Türkçe"}) == "Türkçe"
    assert hd.track_label({"lang": "en", "forced": True}) == "en.forced"
    assert hd.track_label({"lang": "en", "sdh": True}) == "en.sdh"
    assert hd.page_sub_label("https://x/subs/eng.vtt?token=1") == "eng"
    assert hd.page_sub_label("https://x/a8f9c0d1e2b3a4f5.vtt") == ""


def test_language_matching():
    assert hd.wanted("en", {"lang": "en-US"}, ["en"])
    assert hd.wanted("eng", {}, ["en"])
    assert hd.wanted("", {"name": "English"}, ["en"])
    assert not hd.wanted("tr", {"lang": "tr"}, ["en"])
    assert hd.wanted("tr", {"lang": "tr"}, [])
