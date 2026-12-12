import os
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

# The fake site runs on this machine; never send its requests through a proxy.
for var in ("NO_PROXY", "no_proxy"):
    os.environ[var] = ",".join(filter(None, [os.environ.get(var), "127.0.0.1", "localhost"]))

from fakesite import FakeSite  # noqa: E402


def browser_available():
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        return False, "playwright is not installed"
    try:
        with sync_playwright() as p:
            p.chromium.launch().close()
        return True, ""
    except Exception as e:
        return False, "the Playwright browser can't start: " + str(e).splitlines()[0][:120]


_BROWSER = None


def pytest_collection_modifyitems(config, items):
    global _BROWSER
    if not any("browser" in item.keywords for item in items):
        return
    if _BROWSER is None:
        _BROWSER = browser_available()
    ok, why = _BROWSER
    if not ok:
        skip = pytest.mark.skip(reason=why)
        for item in items:
            if "browser" in item.keywords:
                item.add_marker(skip)


@pytest.fixture
def site():
    s = FakeSite()
    yield s
    s.close()


@pytest.fixture
def player_headers(site):
    """The headers the browser would send from inside the player iframe."""
    import hls_download as hd
    return hd.make_headers(f"{site.player_base()}/embed/1")


def issue_token(site, vid):
    """Get a fresh stream link the way the player does (by loading the embed page)."""
    import re
    import urllib.request
    base = f"http://127.0.0.1:{site.port}"   # not "localhost": on Windows that tries IPv6 first (slow)
    html = urllib.request.urlopen(f"{base}/embed/{vid}").read().decode()
    tok = re.search(r"master\.m3u8\?t=(\w+)", html).group(1)
    return f"{base}/hls/{vid}/master.m3u8?t={tok}"


def issue_file_link(site, vid):
    """A fresh direct-file link, the way the page's <video> gets it."""
    import re
    import urllib.request
    base = f"http://127.0.0.1:{site.port}"
    html = urllib.request.urlopen(f"{base}/fplayer/{vid}").read().decode()
    tok = re.search(r"/files/\w+\.mp4\?t=(\w+)", html).group(1)
    return f"{base}/files/{vid}.mp4?t={tok}"


@pytest.fixture
def file_headers(site):
    import hls_download as hd
    return hd.make_headers(f"{site.player_base()}/fplayer/1")
