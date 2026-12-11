"""bulk_grab.py helpers that don't need a browser."""
import json

import pytest

pytest.importorskip("playwright")
import bulk_grab as bg  # noqa: E402


def test_parse_line_alternatives_and_comments():
    assert bg.parse_line("https://a/1 | https://b/1 |https://c/1  # comment | https://d") == [
        "https://a/1", "https://b/1", "https://c/1"]
    assert bg.parse_line("https://a/1 | not-a-link | https://a/1") == ["https://a/1"]
    assert bg.parse_line("# just a comment") == []


def test_read_links_dedupes_by_first_link(tmp_path):
    f = tmp_path / "links.txt"
    f.write_text("https://a/1\n\nhttps://a/2 | https://b/2\nhttps://a/1 | https://z/1\nnope\n", encoding="utf-8")
    assert bg.read_links(str(f)) == [["https://a/1"], ["https://a/2", "https://b/2"]]


def test_pick_steps_by_site(tmp_path):
    for name, url in (("site-a", "https://www.site-a.com/x"), ("b", "https://player.site-b.net/1")):
        (tmp_path / f"{name}.json").write_text(json.dumps({"recorded_on": url, "steps": [{"n": name}]}))
    by_host = bg.load_site_steps(str(tmp_path))
    main = ("main", [])
    assert bg.pick_steps("https://site-a.com/ep1", main, by_host)[0] == "site-a"
    assert bg.pick_steps("https://cdn.player.site-b.net/2", main, by_host)[0] == "b"
    assert bg.pick_steps("https://other.org/1", main, by_host) == main


def test_safe_name():
    assert bg.safe_name('Show: Ep 1 / "Pilot"?', "x") == "Show Ep 1 Pilot"
    assert bg.safe_name("   ", "fallback") == "fallback"
    assert len(bg.safe_name("a" * 500, "x")) == 80


def test_frame_key_ignores_video_ids():
    a = bg.frame_key("https://player.example/embed/AbC123xyz?t=1")
    b = bg.frame_key("https://player.example/embed/QqQ999zzz")
    assert a == b == {"host": "player.example", "path": "/embed/*", "is_top": False}


def test_link_sources():
    link = bg.Link(3, ["https://a/3", "https://b/3"])
    assert link.key == "https://a/3" and link.src_label() == "main link"
    link.src = 1
    assert link.url == "https://b/3" and link.src_label() == "alternative 1"
    assert link.line == "https://a/3 | https://b/3"
