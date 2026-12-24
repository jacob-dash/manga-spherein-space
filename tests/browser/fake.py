"""The real server.py with every source replaced, for the browser tests: AniList, MangaDex and Weeb Central answer from
memory, the data folder is a throwaway, and nothing can reach the owner's account or the internet.

Page images come from https://pages.test, a TLS server of our own that the browser is told to find on this PC, so the
page and its service worker load, save and lose them exactly as they do MangaDex@Home's.

    app.net = "up" | "down" (connections are cut) | "hang" (accepted, never answered)
"""
import datetime
import json
import os
import shutil
import socket
import ssl
import struct
import sys
import tempfile
import threading
import time
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
DATA = Path(tempfile.mkdtemp(prefix="manga-browser-"))
os.environ.update(SPHERE_PG="off", MANGAVIEWER_DATA=str(DATA), SPHERE_LOG_STDOUT="1",
                  MANGAVIEWER_ANILIST_FILE=str(DATA / "no-anilist.json"), NEWSMAP_DIR=str(DATA),
                  SPHERE_AUTH_DIR=str(DATA), MANGAVIEWER_ALERT_WEBHOOK="")
for name in ("DATABASE_URL", "DATABASE_POOL_URL", "MANGAVIEWER_ALERT_FILE"):
    os.environ.pop(name, None)
sys.path.insert(0, str(ROOT))
import server  # noqa: E402

IMAGES = "pages.test"
PAGED, STRIP, SPLIT, UNMATCHED = 101, 102, 103, 104   # AniList ids
UNLISTED_PICK = "01J0P1CKPCKPCKPCKPCKPCKPCK"


def md_id(al, n):
    return f"{al:08d}-0000-4000-8000-{n:012d}"


def png(width, height, seed):
    """A plain picture of this size (small to send, full size once decoded), with a band so pages differ."""
    shade = 40 + seed * 37 % 180
    row = b"\0" + bytes([shade, 90, 200 - shade // 2]) * width
    mark = b"\0" + bytes([240, 240, 240]) * width
    raw = b"".join(mark if (y // 20) % 12 == seed % 12 else row for y in range(height))

    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw, 1)) + chunk(b"IEND", b""))


class App:
    """One running copy. `chapters` = {al: [(volume, number), ...]}, `size` = {al: (width, height)}."""

    def __init__(self):
        self.net, self.hanging = "up", threading.Event()
        self.images_up, self.image_delay, self.slow = True, 0.0, {}   # slow: path prefix -> seconds
        self.image_cache = "no-store"  # a page seen again is asked for again (the sources say to keep them)
        self.asked, self.image_log = [], []
        self.server_shift = 0          # at-home hands out another address each time this changes
        self.pages = {PAGED: 8, STRIP: 12, SPLIT: 4}
        self.size = {PAGED: (900, 1300), STRIP: (800, 2400), SPLIT: (900, 1300)}
        self.chapters = {PAGED: [("1", n) for n in range(1, 7)], STRIP: [("", n) for n in range(1, 5)],
                         SPLIT: [(v, n) for n in (1, 2, 3) for v in ("1", "2")]}
        self.anilist_up = True
        self.entries = {al: {"status": "CURRENT", "progress": 0} for al in (PAGED, STRIP, SPLIT)}
        self.sent = []                 # every change AniList was asked for
        self._png = {}
        self._stubs()
        self._tls()
        app = self

        class Handler(server.Handler):
            def who(self):   # signed in as the owner; a browser with the cookie "guest=1" is a guest link
                return {"id": "1", "login": "owner", "guest": "guest=1" in (self.headers.get("Cookie") or "")}

            def route(self):
                if app.lost(self.connection):
                    self.close_connection = True
                    return
                path = self.path.split("?")[0]
                app.asked.append((time.monotonic(), self.command, self.path))
                for prefix, seconds in list(app.slow.items()):
                    if path.startswith(prefix):
                        time.sleep(seconds)
                super().route()

        self.httpd = server.Server(("127.0.0.1", 0), Handler)
        port = self.httpd.server_address[1]
        self.httpd.hostname = "manga.example"
        self.httpd.local_hosts = set()
        self.httpd.hosts = {f"localhost:{port}"}
        self.httpd.gate = server.Gate()
        self.base = f"http://localhost:{port}"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    # ---- the network going away ----
    def lost(self, sock):
        if self.net == "hang":
            self.hanging.wait(60)
        if self.net != "up":
            try:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii" if os.name != "nt" else "hh", 1, 0))
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            return True
        return False

    def set_net(self, how):
        self.net = how
        if how != "hang":
            self.hanging.set()
            self.hanging = threading.Event()

    def posts(self, path):
        return [p for _, method, p in self.asked if method == "POST" and p.split("?")[0] == path]

    # ---- the sources ----
    def media(self, al):
        title, country = {PAGED: ("Paged Title", "JP"), STRIP: ("Strip Title", "KR"), SPLIT: ("Anthology", "JP"),
                          UNMATCHED: ("Unmatched Title", "JP")}[al]
        return {"id": al, "isAdult": False, "format": "MANGA", "type": "MANGA", "title": {"english": title, "romaji": title},
                "countryOfOrigin": country, "chapters": None, "status": "RELEASING", "coverImage": {}, "startDate": {"year": 2020}}

    def _stubs(self):
        def anilist(query, variables, token=None):
            if not self.anilist_up:
                raise server.Upstream("AniList answered 503")
            if "Media(id" in query and "mediaListEntry" not in query:
                return {"Media": self.media(variables["id"])}
            return {"Page": {"media": [self.media(a) for a in (PAGED, STRIP)], "pageInfo": {"hasNextPage": False}}}

        def as_user(query, variables):
            if not self.anilist_up:
                raise server.Upstream("AniList answered 503")
            if query.startswith("mutation"):
                self.sent.append(dict(variables))
                entry = self.entries.setdefault(variables["m"], {"status": "CURRENT", "progress": 0})
                entry.update({k: variables[k] for k in ("progress", "status") if k in variables})
                return {"SaveMediaListEntry": {**entry, "score": 0}}
            if "MediaListCollection" in query:
                return {"MediaListCollection": {"lists": [{"entries": [
                    {**e, "score": 0, "updatedAt": 1_700_000_000, "media": self.media(a)} for a, e in self.entries.items()]}]}}
            al = variables["m"]
            return {"Media": {"chapters": None, "status": "RELEASING", "mediaListEntry": self.entries.get(al)}}

        def md_get(path, params=None):
            parts = path.strip("/").split("/")
            if path == "/manga":
                al = next((a for a in self.chapters if self.media(a)["title"]["english"] == params["title"]), None)
                return {"data": [{"id": md_id(al, 0), "attributes": {"title": {"en": params["title"]}, "links": {"al": str(al)}}}] if al else []}
            if path == "/chapter":
                return {"data": []}
            al, n = int(parts[-2 if parts[-1] == "feed" else -1].split("-")[0]), int(parts[-2 if parts[-1] == "feed" else -1].split("-")[-1])
            if parts[-1] == "feed":
                rows = [{"id": md_id(al, i), "attributes": {"chapter": str(ch), "volume": vol, "title": "", "pages": self.pages[al],
                         "externalUrl": None, "readableAt": f"2024-01-{i:02d}T00:00:00+00:00"},
                         "relationships": [{"type": "scanlation_group", "attributes": {"name": "Group"}}]}
                        for i, (vol, ch) in enumerate(self.chapters[al], 1)]
                return {"data": rows, "total": len(rows)}
            names = [f"{p:03d}.png" for p in range(1, self.pages[al] + 1)]
            return {"baseUrl": f"https://{IMAGES}/s{self.server_shift}", "chapter": {"hash": f"{al:016x}{n:016x}", "data": names, "dataSaver": names}}

        def wc_get(path, params=None):
            if path == "/search/data":
                if params["text"] != "Unmatched Title":
                    return ""
                return "".join(f'<article class="bg-base-300"><a href="https://weebcentral.com/series/{i}/{s}"></a><img alt="{s} cover">'
                               for i, s in ((UNLISTED_PICK, "Right-One"), ("01J0WRNGWRNGWRNGWRNGWRNGWR", "Other-One")))
            if path.endswith("/full-chapter-list"):
                return "".join(f'<a href="https://weebcentral.com/chapters/01J0CHAPTER0000000000000{n:02d}"><span class="">Chapter {n}</span></a>'
                               for n in (3, 2, 1))
            if path.endswith("/images"):
                return "".join(f'<img src="https://{IMAGES}/wc/104-1/{p:03d}.png" alt="Page {p}">' for p in range(1, 4))
            return "<html></html>"

        server.anilist, server.anilist_as_user, server.md_get, server.wc_get = anilist, as_user, md_get, wc_get
        server.anilist_account = lambda: {"accessToken": "none", "user": {"id": 1}}
        server.warm_later = lambda entries: None

    def reset(self):
        """Everything as it was at the start: no places, no picks, AniList at 0."""
        for kv in vars(server).values():
            if isinstance(kv, server.sphere_pg.KV) and kv.data is not None:
                kv.data.clear()
        for c in (server.cache, server.list_cache, server.chapter_cache):
            c.data.clear()
        self.set_net("up")
        self.images_up, self.image_delay, self.slow, self.anilist_up, self.server_shift = True, 0.0, {}, True, 0
        self.entries = {al: {"status": "CURRENT", "progress": 0} for al in (PAGED, STRIP, SPLIT)}
        for log in (self.sent, self.asked, self.image_log):
            log.clear()

    # ---- the page images ----
    def _tls(self):
        from cryptography import x509
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import ec
        key, name = ec.generate_private_key(ec.SECP256R1()), x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, IMAGES)])
        now = datetime.datetime.now(datetime.timezone.utc)
        cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
                .serial_number(1).not_valid_before(now - datetime.timedelta(days=1)).not_valid_after(now + datetime.timedelta(days=2))
                .add_extension(x509.SubjectAlternativeName([x509.DNSName(IMAGES)]), False).sign(key, hashes.SHA256()))
        pem = DATA / "pages.pem"
        pem.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
                        + cert.public_bytes(serialization.Encoding.PEM))
        app = self

        class Images(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"
            timeout = 60

            def log_message(self, *_):
                pass

            def do_GET(self):
                if app.lost(self.connection) or not app.images_up:
                    self.close_connection = True
                    return
                time.sleep(app.image_delay)
                app.image_log.append(self.path)
                name, page = self.path.split("?")[0].split("/")[-2:]
                al = int(name.split("-")[0]) if "-" in name else int(name[:16], 16)
                seed = int(page.split(".")[0])
                size = app.size.get(al, (900, 1300))
                body = app._png.get((size, seed)) or app._png.setdefault((size, seed), png(*size, seed))
                self.send_response(200)
                for k, v in (("Content-Type", "image/png"), ("Content-Length", str(len(body))), ("Access-Control-Allow-Origin", "*"),
                             ("Cache-Control", app.image_cache)):
                    self.send_header(k, v)
                self.end_headers()
                self.wfile.write(body)

        class Quiet(ThreadingHTTPServer):
            daemon_threads = True

            def handle_error(self, *_):
                pass
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(pem)
        self.images = Quiet(("127.0.0.1", 0), Images)
        self.images.socket = context.wrap_socket(self.images.socket, server_side=True, do_handshake_on_connect=False)
        self.image_port = self.images.server_address[1]
        threading.Thread(target=self.images.serve_forever, daemon=True).start()

    def browser_args(self):
        """Chromium finds pages.test here, and nothing else anywhere."""
        return ["--ignore-certificate-errors", "--disable-background-networking", "--disable-component-update",
                f"--host-resolver-rules=MAP {IMAGES}:443 127.0.0.1:{self.image_port}, MAP * ~NOTFOUND, EXCLUDE localhost, EXCLUDE 127.0.0.1"]

    def close(self):
        self.set_net("up")
        self.httpd.shutdown()
        self.images.shutdown()
        self.httpd.server_close()
        self.images.server_close()
        shutil.rmtree(DATA, ignore_errors=True)


if __name__ == "__main__":   # look at it by hand
    a = App()
    print(json.dumps({"base": a.base, "args": a.browser_args()}))
    threading.Event().wait()
