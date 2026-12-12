"""
A fake video site for the tests. It behaves like the sites the tool is made for:

  /watch/<vid>            outer page; the player is an iframe from another origin
                          (localhost vs 127.0.0.1), an ad stream plays before the video
  /watch/<vid>?flow=steps the player only appears after clicking "Devam", then
                          "Server 2", then the play button (for record / replay)
  /hls/<vid>/master.m3u8  2 qualities (360p / 720p) + subtitle tracks, token in the URL
  /watch/<vid>?flow=file  no HLS: a custom HTML5 <video> player in an iframe plays a small ad
                          file, then /files/<vid>.mp4 (byte ranges, token, referer check)

and can misbehave on purpose: refuse requests without the right Referer, fail
pieces with 503, serve an HTML error page instead of video, let a link expire
after N pieces, encrypt with AES-128, use DRM, or 404 the page.

Everything is generated, so tests can compare the downloaded file with expected().
"""
import collections
import re
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

KEY = bytes(range(16))
IV = "0x000102030405060708090a0b0c0d0e0f"
QUALITIES = {"360": (640, 360, 800_000), "720": (1280, 720, 2_500_000)}
AD_SEGMENTS = 3

EN_PIECES = [
    "WEBVTT\nX-TIMESTAMP-MAP=MPEGTS:900000,LOCAL:00:00:00.000\n\n"
    "1\n00:00:01.000 --> 00:00:04.000\nHello <i>there</i>\n\n"
    "00:00:28.000 --> 00:00:32.500\nThis line spans two pieces\n",
    "WEBVTT\nX-TIMESTAMP-MAP=MPEGTS:900000,LOCAL:00:00:00.000\n\n"
    "00:00:28.000 --> 00:00:32.500\nThis line spans two pieces\n\n"
    "00:00:40.000 --> 00:00:42.000 align:start position:10%\n<c.yellow>Second</c> line\n",
    "WEBVTT\n\n01:02.500 --> 01:05.000\n<v Bob>Third</v> line\n",
]
TR_FILE = "WEBVTT\n\n00:00:01.000 --> 00:00:04.000\nMerhaba\n"
PAGE_ENG = "\n\n".join(EN_PIECES)   # the same English cues, as one file the player loads itself
THUMBS = ("WEBVTT\n\n00:00:00.000 --> 00:00:10.000\nsprite.jpg#xywh=0,0,160,90\n\n"
          "00:00:10.000 --> 00:00:20.000\nsprite.jpg#xywh=160,0,160,90\n")


def segment_bytes(vid, quality, i, size):
    head = f"seg {vid} {quality} {i} ".encode()
    return (b"\x47" + head * (size // len(head) + 1))[:size]


def file_bytes(vid, size):
    head = f"file {vid} ".encode()
    return (b"\x00\x00\x00\x18ftypmp42" + head * (size // len(head) + 1))[:size]


def encrypt(data, seq_iv_hex=IV):
    from cryptography.hazmat.primitives import padding
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
    p = padding.PKCS7(128).padder()
    data = p.update(data) + p.finalize()
    e = Cipher(algorithms.AES(KEY), modes.CBC(bytes.fromhex(seq_iv_hex[2:]))).encryptor()
    return e.update(data) + e.finalize()


class FakeSite:
    def __init__(self):
        self.segments = 6          # real video: 6 pieces x 30 s = 3 minutes
        self.seg_seconds = 30
        self.seg_size = 20_000
        self.seg_delay = 0.0       # seconds to wait before sending each piece
        self.require_referer = True
        self.encrypt = False
        self.drm = False
        self.subtitles = True
        self.page_subs = True      # the player also loads eng.vtt + a thumbnails .vtt itself
        self.dead = set()          # video ids whose page is 404
        self.fail_first = {}       # piece index -> how many 503s before it works
        self.html_once = set()     # piece indexes answered once with an HTML error page
        self.expire_after = {}     # video id -> pieces / file requests a token serves before it "expires"
        self.file_size = 3_000_000  # direct video files (flow=file)
        self.ad_file_size = 300_000
        self.file_type = "video/mp4"
        self.ranges = True         # False: the file server ignores Range and always sends everything
        self.file_html_once = False  # answer the first ranged request after the start with an HTML page
        self.real_files = {}       # video id -> bytes of a real video file to serve instead
        self.range_cap = None      # bytes: answer at most this much per range request (like a 2 MB cap)
        self.ranges_open_ended = False  # answer every range with the rest of the file (ignore its end)
        self.one_file_link = False  # like a site that plays one video at a time: a new link cancels the others
        self.file_needs_browser_headers = False  # refuse files unless Sec-Fetch-Dest: video (as <video> sends)
        self.counts = collections.Counter()
        self._tokens = {}          # token -> [video id, pieces served]
        self._lock = threading.Lock()
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), self._handler())
        self.srv.daemon_threads = True
        self.port = self.srv.server_address[1]
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    # -------------------------------------------------------------- helpers
    def page(self, vid, flow=None):
        return f"http://127.0.0.1:{self.port}/watch/{vid}" + (f"?flow={flow}" if flow else "")

    def player_base(self):
        return f"http://localhost:{self.port}"

    def expected(self, vid, quality="720"):
        return b"".join(segment_bytes(vid, quality, i, self.seg_size) for i in range(self.segments))

    def expected_file(self, vid):
        return self.real_files.get(vid) or file_bytes(vid, self.file_size)

    def file_requests(self, vid):
        return self.counts[f"/files/{vid}.mp4"]

    def piece_requests(self, vid, quality="720"):
        return sum(n for k, n in self.counts.items() if k.startswith(f"/hls/{vid}/{quality}/"))

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()

    # -------------------------------------------------------------- pages
    def _watch(self, vid, flow):
        title = f"Fake Show - Episode {vid}"
        embed = f"{self.player_base()}/embed/{vid}" + ("?flow=steps" if flow == "steps" else "")
        if flow == "file":
            embed = f"{self.player_base()}/fplayer/{vid}"
        if flow == "steps":
            body = (f"<button id=go class='btn devam' onclick=\"document.getElementById('w').innerHTML="
                    f"'<iframe src={embed} width=640 height=360></iframe>'\">Devam</button><div id=w></div>")
        else:
            body = f"<iframe src='{embed}' width=640 height=360></iframe>"
        return f"<html><head><title>{title}</title></head><body><h1>{title}</h1>{body}</body></html>"

    def _embed(self, vid, flow):
        tok = uuid.uuid4().hex[:12]
        with self._lock:
            self._tokens[tok] = [vid, 0]
        subs = ("fetch('/page-subs/eng.vtt');fetch('/page-subs/thumbs.vtt');" if self.page_subs else "")
        play = ("fetch('/hls/ad/ad.m3u8').then(r=>r.text()).then(()=>fetch('/hls/ad/0.ts'));"
                f"setTimeout(()=>{{fetch('/hls/{vid}/master.m3u8?t={tok}');{subs}}},1500);")
        if flow == "steps":
            return ("<html><body><ul class=servers><li>Server 1</li>"
                    "<li onclick=\"document.getElementById('p').style.display='block'\">Server 2</li></ul>"
                    "<div id=p class=big-play style='display:none;width:300px;height:150px;background:#000;"
                    f"color:#fff' onclick=\"if(window.s)return;window.s=1;{play}\">play</div></body></html>")
        return f"<html><body style='background:#000'><script>{play}</script></body></html>"

    def _file_player(self, vid):
        """Like a site's own player: an HTML5 <video>, an ad file first, then the episode."""
        tok = uuid.uuid4().hex[:12]
        with self._lock:
            if self.one_file_link:
                self._tokens.clear()
            self._tokens[tok] = [vid, 0]
        return ("<html><body style='margin:0;background:#000'><div class=cvd-player>"
                "<video id=v muted playsinline autoplay src='/files/ad.mp4'></video>"
                "<div class=cvd-hold-speed></div></div><script>"
                f"setTimeout(()=>{{const v=document.getElementById('v');v.src='/files/{vid}.mp4?t={tok}';"
                "v.play().catch(()=>{});}, 1500);</script></body></html>")

    def _file(self, h, data, ctype):
        rng = h.headers.get("Range", "")
        m = re.match(r"bytes=(\d+)-(\d*)", rng)
        if not m or not self.ranges:
            return h.send(200, data, ctype)
        a = int(m.group(1))
        b = min(int(m.group(2)) if m.group(2) and not self.ranges_open_ended else len(data) - 1, len(data) - 1)
        if a >= len(data):
            return h.send(416, "")
        if self.range_cap:
            b = min(b, a + self.range_cap - 1)
        h.send_response(206)
        h.send_header("Content-Type", ctype)
        h.send_header("Content-Range", f"bytes {a}-{b}/{len(data)}")
        h.send_header("Content-Length", str(b - a + 1))
        h.send_header("Accept-Ranges", "bytes")
        h.end_headers()
        try:
            h.wfile.write(data[a:b + 1])
        except (BrokenPipeError, ConnectionResetError):
            pass  # the client had what it needed and hung up

    # -------------------------------------------------------------- playlists
    def _master(self, vid, tok):
        lines = ["#EXTM3U"]
        if self.subtitles:
            lines += [f'#EXT-X-MEDIA:TYPE=SUBTITLES,GROUP-ID="subs",NAME="English",LANGUAGE="en",'
                      f'DEFAULT=YES,URI="subs/en.m3u8?t={tok}"',
                      f'#EXT-X-MEDIA:TYPE=SUBTITLES,GROUP-ID="subs",NAME="Türkçe",LANGUAGE="tr",'
                      f'URI="subs/tr.vtt?t={tok}"',
                      '#EXT-X-MEDIA:TYPE=SUBTITLES,GROUP-ID="other",NAME="Other group",LANGUAGE="de",'
                      'URI="subs/de.vtt"']
        for q, (w, h, bw) in QUALITIES.items():
            lines.append(f"#EXT-X-STREAM-INF:BANDWIDTH={bw},RESOLUTION={w}x{h}"
                         + (',SUBTITLES="subs"' if self.subtitles else ""))
            lines.append(f"{q}.m3u8?t={tok}")
        return "\n".join(lines) + "\n"

    def _media(self, vid, q, tok):
        lines = ["#EXTM3U", "#EXT-X-VERSION:3", f"#EXT-X-TARGETDURATION:{self.seg_seconds}"]
        if self.drm:
            lines.append('#EXT-X-KEY:METHOD=SAMPLE-AES,URI="skd://drm",KEYFORMAT="com.apple.streamingkeydelivery"')
        elif self.encrypt:
            lines.append(f'#EXT-X-KEY:METHOD=AES-128,URI="/key.bin",IV={IV}')
        for i in range(self.segments):
            lines += [f"#EXTINF:{self.seg_seconds}.0,", f"{q}/{i}.ts?t={tok}"]
        return "\n".join(lines + ["#EXT-X-ENDLIST"]) + "\n"

    @staticmethod
    def _sub_playlist(tok):
        lines = ["#EXTM3U", "#EXT-X-TARGETDURATION:30"]
        for i in range(len(EN_PIECES)):
            lines += ["#EXTINF:30.0,", f"en/{i}.vtt?t={tok}"]
        return "\n".join(lines + ["#EXT-X-ENDLIST"]) + "\n"

    # -------------------------------------------------------------- server
    def _handler(self):
        site = self

        class H(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                pass

            def send(self, code, body=b"", ctype="text/plain"):
                if isinstance(body, str):
                    body = body.encode()
                self.send_response(code)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Access-Control-Allow-Origin", "*")
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                try:
                    self.route()
                except (BrokenPipeError, ConnectionResetError):
                    pass

            def route(self):
                u = urlparse(self.path)
                path, q = u.path, parse_qs(u.query)
                tok = q.get("t", [""])[0]
                flow = q.get("flow", [None])[0]
                with site._lock:
                    site.counts[path] += 1
                    n_seen = site.counts[path]
                if path == "/favicon.ico":
                    return self.send(404)
                if path == "/page-subs/eng.vtt":
                    return self.send(200, PAGE_ENG, "text/vtt")
                if path == "/page-subs/thumbs.vtt":
                    return self.send(200, THUMBS, "text/vtt")
                m = re.match(r"^/watch/(\w+)$", path)
                if m:
                    if m.group(1) in site.dead:
                        return self.send(404, "<html><body>Not found</body></html>", "text/html")
                    return self.send(200, site._watch(m.group(1), flow), "text/html")
                m = re.match(r"^/embed/(\w+)$", path)
                if m:
                    return self.send(200, site._embed(m.group(1), flow), "text/html")
                m = re.match(r"^/fplayer/(\w+)$", path)
                if m:
                    return self.send(200, site._file_player(m.group(1)), "text/html")
                if path.startswith(("/hls/", "/files/")) or path == "/key.bin":
                    ref = self.headers.get("Referer", "")
                    if site.require_referer and "/embed/" not in ref and "/fplayer/" not in ref:
                        return self.send(403, "<html>Forbidden</html>", "text/html")
                if path == "/files/ad.mp4":
                    return site._file(self, site.real_files.get("ad") or file_bytes("ad", site.ad_file_size),
                                      site.file_type)
                m = re.match(r"^/files/(\w+)\.mp4$", path)
                if m:
                    vid = m.group(1)
                    with site._lock:
                        t = site._tokens.get(tok)
                        limit = site.expire_after.get(vid)
                        bad = t is None or t[0] != vid or (limit is not None and t[1] >= limit)
                        if not bad:
                            t[1] += 1
                    if bad:
                        return self.send(403, "<html>Link expired</html>", "text/html")
                    if site.file_needs_browser_headers and self.headers.get("Sec-Fetch-Dest") != "video":
                        return self.send(403, "<html>Downloads not allowed</html>", "text/html")
                    start = re.match(r"bytes=(\d+)", self.headers.get("Range", ""))
                    if site.file_html_once and start and int(start.group(1)) > 0:
                        site.file_html_once = False
                        return self.send(200, "<!DOCTYPE html><html>Error</html>", "text/html")
                    return site._file(self, site.expected_file(vid), site.file_type)
                if path == "/key.bin":
                    return self.send(200, KEY, "application/octet-stream")
                m = re.match(r"^/hls/ad/ad\.m3u8$", path)
                if m:
                    body = "#EXTM3U\n#EXT-X-TARGETDURATION:4\n" + "".join(
                        f"#EXTINF:4.0,\n{i}.ts\n" for i in range(AD_SEGMENTS)) + "#EXT-X-ENDLIST\n"
                    return self.send(200, body, "application/vnd.apple.mpegurl")
                if re.match(r"^/hls/ad/\d+\.ts$", path):
                    return self.send(200, segment_bytes("ad", "ad", 0, 2000), "video/mp2t")
                m = re.match(r"^/hls/(\w+)/(.+)$", path)
                if not m:
                    return self.send(404)
                vid, rest = m.groups()
                if rest == "subs/de.vtt":
                    return self.send(200, "WEBVTT\n\n00:00:01.000 --> 00:00:02.000\nHallo\n", "text/vtt")
                with site._lock:
                    t = site._tokens.get(tok)
                    limit = site.expire_after.get(vid)
                    expired = t is None or t[0] != vid or (limit is not None and t[1] >= limit)
                if expired:
                    return self.send(403, "<html>Link expired</html>", "text/html")
                if rest == "master.m3u8":
                    return self.send(200, site._master(vid, tok), "application/vnd.apple.mpegurl")
                if rest in ("360.m3u8", "720.m3u8"):
                    return self.send(200, site._media(vid, rest[:3], tok), "application/vnd.apple.mpegurl")
                if rest == "subs/en.m3u8":
                    return self.send(200, site._sub_playlist(tok), "application/vnd.apple.mpegurl")
                if rest == "subs/tr.vtt":
                    return self.send(200, TR_FILE, "text/vtt")
                m = re.match(r"^subs/en/(\d+)\.vtt$", rest)
                if m:
                    return self.send(200, EN_PIECES[int(m.group(1))], "text/vtt")
                m = re.match(r"^(360|720)/(\d+)\.ts$", rest)
                if m:
                    i = int(m.group(2))
                    with site._lock:
                        t[1] += 1
                    if site.seg_delay:
                        time.sleep(site.seg_delay)
                    if n_seen <= site.fail_first.get(i, 0):
                        return self.send(503, "busy")
                    if i in site.html_once and n_seen == 1:
                        return self.send(200, "<!DOCTYPE html><html>Error</html>", "text/html")
                    data = segment_bytes(vid, m.group(1), i, site.seg_size)
                    if site.encrypt:
                        data = encrypt(data)
                    return self.send(200, data, "video/mp2t")
                return self.send(404)

        return H
