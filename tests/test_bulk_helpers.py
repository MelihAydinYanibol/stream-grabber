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


# ---------------------------------------------------------------- polite mode
def run_args(*extra):
    """Parse 'bulk_grab.py run' arguments without running anything."""
    import sys
    from unittest import mock
    with mock.patch.object(bg, "run") as run, mock.patch.object(sys, "argv", ["bulk_grab.py", "run", "l.txt", "s.json", *extra]):
        bg.main()
    return run.call_args[0][0]


def test_polite_is_on_by_default_and_only_lowers_settings():
    a = run_args("--pages", "3", "--parallel", "4", "--threads", "16", "--limit", "100", "--retries", "3")
    assert a.polite and a.pause == (8.0, 25.0)
    changes = bg.apply_polite(a)
    assert (a.pages, a.parallel, a.threads, a.limit, a.retries) == (1, 1, 4, 30, 1)
    assert len(changes) == 5

    a = run_args("--pages", "1", "--parallel", "1", "--threads", "2", "--limit", "10", "--retries", "0")
    assert bg.apply_polite(a) == [] and (a.threads, a.limit, a.retries) == (2, 10, 0)   # gentler: kept


def test_no_polite_keeps_settings():
    a = run_args("--no-polite", "--pages", "3", "--threads", "16")
    assert not a.polite
    assert bg.apply_polite(a) == [] and (a.pages, a.threads, a.limit) == (3, 16, 0)


def test_parse_pause():
    assert bg.parse_pause("8-25") == (8.0, 25.0)
    assert bg.parse_pause(" 5 - 5 ") == (5.0, 5.0)
    assert bg.parse_pause("12") == (12.0, 12.0)
    for bad in ("25-8", "-3", "x", "1-99999"):
        with pytest.raises(Exception):
            bg.parse_pause(bad)


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


def test_pacer_spaces_visits_to_the_same_site():
    clock = Clock()
    p = bg.Pacer(pause=(10, 20), now=clock, rand=lambda lo, hi: 15)
    a, b = p.host("https://www.site-a.com/ep1"), p.host("https://site-b.com/x")
    assert a == "site-a.com" and p.wait_needed(a) == 0
    assert p.visit_done(a, ok=True) is None
    assert p.wait_needed(a) == 15 and p.wait_needed(b) == 0     # other sites aren't held up
    clock.t += 15
    assert p.wait_needed(a) == 0


def test_pacer_backs_off_and_finally_stops():
    clock = Clock()
    p = bg.Pacer(pause=(0, 0), cooldown=600, fail_streak=3, max_cooldowns=2, now=clock)
    h = "site.com"
    assert p.visit_done(h, ok=False) is None and p.visit_done(h, ok=False) is None
    assert p.visit_done(h, ok=False) == ("cooldown", 600)       # 3 failures in a row
    assert p.wait_needed(h) == 600
    clock.t += 600
    assert p.visit_done(h, ok=True) is None                     # a success resets the streak
    assert p.visit_done(h, ok=False, pushback=True) == ("cooldown", 600)   # 429/403: at once
    clock.t += 600
    assert p.visit_done(h, ok=False, pushback=True) == ("stop", None)


def test_pacer_without_backoff_never_pauses():
    p = bg.Pacer(pause=(0, 0), backoff=False, now=Clock())
    for _ in range(10):
        assert p.visit_done("x", ok=False, pushback=True) is None
    assert p.wait_needed("x") == 0
