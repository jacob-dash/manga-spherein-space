"""MangaViewer: a manga tracker and reader for a phone browser (manga.spherein.space).

Titles, covers and lists come from AniList (type MANGA); the chapters themselves
come from two sources, both found by the AniList id:

  * MangaDex (api.mangadex.org): matched exactly through the `links.al` field of
    its manga records. Pages come from MangaDex@Home (the at-home server URLs the
    API hands out), loaded by the reader's browser straight from that network.
  * Weeb Central (weebcentral.com): for the licensed titles MangaDex has no
    chapters of. Its series pages link to AniList, which gives the exact match.
    Its page images load straight from its image hosts too (no Referer needed).

A page that fails to load directly is fetched once more through /img here (only
hosts that a chapter of these sources pointed at).

Reading the last page of a chapter moves the AniList progress up (never down),
with the AniList account connected in NewsMap (its DPAPI-sealed data/anilist.json),
as AnimeViewer does for anime.

It runs in the sphere k3s cluster (two pods, data in PostgreSQL through sphere_pg.py); the Windows copy on
127.0.0.1:8799 is the rollback. Either way the sphere-auth gateway is the only way in from outside: every request
needs its v2 X-Sphere-Auth assertion for this host, for one of the gateway's allowedGithubIds. It has no sign-in
of its own. Requests made on this PC itself (loopback, or a pod through `sk port-forward`) count as the owner only
with the X-Manga-Token header; without it they are treated like a guest link.

Python 3.10+, with cryptography (the sphere-auth verifier) and psycopg (requirements.txt):
    python server.py [--port 8799] [--dry-run] [--import-legacy DIR]
"""
import argparse
import base64
import gzip
import hashlib
import http.client
import ipaddress
import json
import os
import re
import secrets
import socket
import ssl
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from html import unescape
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, urlencode, urlsplit

ROOT = Path(__file__).resolve().parent
STATE = Path(os.environ.get("MANGAVIEWER_DATA") or Path(os.environ.get("LOCALAPPDATA") or ROOT) / "MangaViewer")
STATE.mkdir(parents=True, exist_ok=True)


def _console(stream):
    """A real console window (on Windows, NUL also says it is a terminal, so ask the console itself)."""
    try:
        if stream is None or not stream.isatty():
            return False
        if os.name != "nt":
            return True
        import ctypes
        import msvcrt
        mode = ctypes.c_uint32()
        return bool(ctypes.windll.kernel32.GetConsoleMode(msvcrt.get_osfhandle(stream.fileno()), ctypes.byref(mode)))
    except (AttributeError, ValueError, OSError):
        return False


class _RotatingLog:
    """server.log, moved aside to server.log.1 whenever it passes 2 MB (at start and while running)."""
    LIMIT = 2_000_000
    on_reopen = None   # set by watch_for_stalls: re-arms faulthandler on the new file at once

    def __init__(self, path):
        self.path, self.lock = path, threading.RLock()
        try:
            if path.stat().st_size > self.LIMIT:
                path.replace(path.with_suffix(".log.1"))
        except OSError:
            pass
        self.f = open(path, "a", buffering=1, encoding="utf-8")

    def write(self, text):
        with self.lock:
            n = self.f.write(text)
            if "\n" in text:
                try:
                    if os.fstat(self.f.fileno()).st_size > self.LIMIT:
                        self.f.close()   # Windows cannot rename a file that is open
                        try:
                            self.path.replace(self.path.with_suffix(".log.1"))
                        except OSError:
                            pass
                        self.f = open(self.path, "a", buffering=1, encoding="utf-8")
                        if _RotatingLog.on_reopen:
                            _RotatingLog.on_reopen()
                except (OSError, ValueError):
                    pass
            return n

    def flush(self):
        with self.lock:
            self.f.flush()

    def isatty(self):
        return False

    def fileno(self):
        return self.f.fileno()

    def __getattr__(self, name):
        return getattr(self.f, name)


# No console (pythonw, or started detached with output thrown away): keep a log, moved aside past 2 MB.
# In a container (SPHERE_LOG_STDOUT=1) the output stays on stdout for the cluster's log.
if not (_console(sys.stdout) and _console(sys.stderr)) and not os.environ.get("SPHERE_LOG_STDOUT"):
    sys.stdout = sys.stderr = _RotatingLog(STATE / "server.log")

sys.path.insert(0, str(ROOT))
from sphere_auth import identity as sphere_identity  # noqa: E402
from sphere_errors import Errors  # noqa: E402
from sphere_kit import build_info, health, write_json  # noqa: E402
import sphere_pg  # noqa: E402
import sphere_search  # noqa: E402

WEB = ROOT / "web"
OPEN = {   # served without a session
    "/manifest.json": (WEB / "manifest.json", "application/manifest+json"),
    "/icon.svg": (WEB / "icon.svg", "image/svg+xml"),
    "/tv.js": (WEB / "tv.js", "text/javascript"),
    "/sphere-ui.css": (WEB / "sphere-ui.css", "text/css"),   # shared theme tokens (auth-spherein-space/clients)
    "/sphere-media.css": (WEB / "sphere-media.css", "text/css"),   # browse UI shared with anime, manga and west
}
REVALIDATE = {"/tv.js", "/sphere-ui.css", "/sphere-media.css"}   # change with the page: always asked again (ETag), never stale
# The service worker (offline chapters): served to anyone signed in, never cached by the browser's HTTP cache.
# Its own policy lets it fetch page images from the sources (https:) when the page asks it to save a chapter.
SW_FILE = WEB / "sw.js"
SW_CSP = "default-src 'none'; connect-src 'self' https:; img-src 'self' https:"
HEADERS = {
    "X-Robots-Tag": "noindex, nofollow",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",   # page images are asked for without saying which site shows them
    "X-Frame-Options": "DENY",
    # The strict default (JSON, icons, the sign-in pages); the app page and /img set their own.
    "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; img-src 'self'; frame-ancestors 'none'; "
                               "base-uri 'none'; form-action 'none'",
}
# The app page: its inline script is allowed by hash (worked out from index.html as it is on disk),
# so an injected <script> or event handler never runs. Page images come from changing hosts, hence https:.
APP_CSP = ("default-src 'self'; script-src 'self' {hashes} 'report-sample'; style-src 'self' 'unsafe-inline'; img-src 'self' https: data: blob:; "
           "connect-src 'self'; object-src 'none'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'; "
           "report-uri /csp-report")
# A relayed page image: never a document that can run anything, even if opened on its own.
IMG_CSP = "default-src 'none'; style-src 'unsafe-inline'; sandbox"
IMAGE_TYPES = {"image/jpeg", "image/png", "image/webp", "image/gif", "image/avif"}
IMAGE_MAX = 20_000_000
DRY_RUN = False   # --dry-run: AniList changes (and alerts) are logged, not sent
PUBLIC_HOST = "manga.spherein.space"   # --hostname


def log(*parts):
    print(time.strftime("%Y-%m-%d %H:%M:%S"), *parts, flush=True)


class Problem(Exception):
    def __init__(self, status, text):
        super().__init__(text)
        self.status, self.text = status, text


class Busy(Problem):
    """Too many requests already waiting for a source: answered at once instead of queued (never cached)."""

    def __init__(self, text="Busy right now. Try again in a moment."):
        super().__init__(503, text)


class Upstream(Exception):
    """A source that could not be reached or answered nonsense."""


CONTROL = re.compile(r"[\x00-\x1f\x7f]")


# ----------------------------------------------------------- fetching ----

API_UA = "MangaViewer/1.0 (personal reader)"
BROWSER_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36"


def fetch(url, params=None, data=None, headers=None, timeout=20, form=None):
    """(status, body bytes). Network failures raise Upstream."""
    if params:
        url += ("&" if "?" in url else "?") + urlencode(params, doseq=True)
    h = {"User-Agent": API_UA, "Accept": "application/json", **(headers or {})}
    body = None
    if data is not None:
        body, h["Content-Type"] = json.dumps(data).encode(), "application/json"
    elif form is not None:
        body, h["Content-Type"] = urlencode(form).encode(), "application/x-www-form-urlencoded"
    req = urllib.request.Request(url, data=body, headers=h, method="POST" if body is not None else "GET")

    def read(r):
        got = r.read(FETCH_MAX + 1)
        if len(got) > FETCH_MAX:
            raise Upstream(f"{urlsplit(url).netloc}: answer too large")
        return got
    try:
        with same_host_opener.open(req, timeout=timeout) as r:
            return r.status, read(r)
    except urllib.error.HTTPError as e:
        try:
            return e.code, read(e)
        finally:
            e.close()
    except (urllib.error.URLError, OSError, ValueError, http.client.HTTPException) as e:
        raise Upstream(f"{urlsplit(url).netloc}: {type(e).__name__}") from None


FETCH_MAX = 8_000_000   # the largest answer read from a source (a long series' full chapter list is ~2 MB)


class _SameHostRedirect(urllib.request.HTTPRedirectHandler):
    """Follows a redirect only to https on the same host; anything else comes back as the 3xx itself."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        a, b = urlsplit(req.full_url), urlsplit(newurl)
        if b.scheme != "https" or (b.hostname or "").lower() != (a.hostname or "").lower():
            return None
        return super().redirect_request(req, fp, code, msg, headers, newurl)


class _SharedTLS(urllib.request.HTTPSHandler):
    """One TLS context for every request to a source, made at the first one. urllib otherwise builds a new
    one per request, which reads Windows' certificate store again each time (about 25 ms of CPU)."""

    shared = None

    @staticmethod
    def context():
        if _SharedTLS.shared is None:
            context = ssl.create_default_context()
            context.set_alpn_protocols(["http/1.1"])
            _SharedTLS.shared = context
        return _SharedTLS.shared

    def https_open(self, req):
        return self.do_open(http.client.HTTPSConnection, req, context=self.context())


same_host_opener = urllib.request.build_opener(_SameHostRedirect, _SharedTLS)


def fetch_json(url, params=None, **kw):
    status, body = fetch(url, params, **kw)
    if status >= 400:
        raise Upstream(f"{urlsplit(url).netloc} answered {status}")
    try:
        return json.loads(body)
    except ValueError:
        raise Upstream(f"{urlsplit(url).netloc} sent no JSON") from None


class Pace:
    """At most `per_second` requests to one site, spread out (MangaDex allows ~5/s per IP). A request that would
    wait longer than `limit` seconds for its turn is refused (Busy, 503) instead of queued: a flood of distinct
    searches must not put everyone else's requests minutes behind, each holding a thread."""

    def __init__(self, per_second, limit=8.0):
        self.gap, self.limit, self.lock, self.next = 1 / per_second, limit, threading.Lock(), 0.0

    def wait(self):
        with self.lock:
            now = time.monotonic()
            at = max(now, self.next)
            if at - now > self.limit:
                raise Busy()
            self.next = at + self.gap
        if at > now:
            time.sleep(at - now)


NOT_FOUND_KEEP = 300   # a title or chapter a source says does not exist is not asked for again for this long
FAILURE_KEEP = 20      # nor is a source that just failed, by everyone waiting on the same key


class TTLCache:
    """key -> value for a while. Requests for the same missing key at the same time wait for one answer, and a
    not-found or failed answer is kept briefly too, so the waiters (and repeats) don't each ask the source again.

    `max_weight` with `weigh(value)` bounds the entries by their size (chapter lists), not only their number."""

    def __init__(self, size=1000, max_weight=None, weigh=None):
        self.size, self.data, self.lock, self.pending, self.swept = size, {}, threading.Lock(), {}, 0.0
        self.max_weight, self.weigh, self.weight = max_weight, weigh, 0

    def get(self, key, seconds, make, force=False, ttl_of=None):
        """`ttl_of(value)`, when given, picks how long this particular value is kept."""
        if not force and (hit := self.fresh(key)):
            return self._value(hit)
        with self.lock:
            gate = self.pending.setdefault(key, threading.Lock())
        try:
            with gate:
                if not force and (hit := self.fresh(key)):
                    return self._value(hit)
                try:
                    value = make()
                except Busy:
                    raise
                except Problem as e:
                    if e.status == 404:
                        self.put(key, None, NOT_FOUND_KEEP, error=(Problem, (e.status, e.text)))
                    raise
                except Upstream as e:
                    self.put(key, None, FAILURE_KEEP, error=(Upstream, (str(e),)))
                    raise
                self.put(key, value, ttl_of(value) if ttl_of else seconds)
                return value
        finally:
            with self.lock:
                if self.pending.get(key) is gate:
                    del self.pending[key]

    @staticmethod
    def _value(hit):
        if hit[4]:   # a kept failure: raised anew each time (re-raising one instance would grow its traceback)
            kind, args = hit[4]
            raise kind(*args)
        return hit[1]

    def fresh(self, key):
        hit = self.data.get(key)
        return hit if hit and time.time() - hit[0] < hit[2] else None

    def _drop(self, key):   # with the lock held
        old = self.data.pop(key, None)
        if old:
            self.weight -= old[3]

    def put(self, key, value, seconds=3600, error=None):
        w = self.weigh(value) if self.weigh and error is None else 1
        with self.lock:
            now = time.time()
            if now - self.swept > 60:   # entries past their own lifetime are never served again: they go
                self.swept = now
                for k in [k for k, v in self.data.items() if now - v[0] > v[2]]:
                    self._drop(k)
            self._drop(key)
            if len(self.data) >= self.size:   # the older half goes
                for k in sorted(self.data, key=lambda k: self.data[k][0])[: self.size // 2]:
                    self._drop(k)
            self.data[key] = (now, value, seconds, w, error)
            self.weight += w
            while self.max_weight and self.weight > self.max_weight and len(self.data) > 1:
                self._drop(min((k for k in self.data if k != key), key=lambda k: self.data[k][0]))

    def drop(self, *keys):
        with self.lock:
            for k in keys:
                self._drop(k)


cache = TTLCache()
# Chapter lists are the big answers (a long series is ~1000 rows, roughly 1 MB in memory), so they get their own
# caches bounded by row count: the raw lists by source id (titles that share a source share one copy), and the
# per-title answers (which point at those same lists). Together they stay well inside the pod's memory limit.
LIST_ROWS_MAX = 25_000
list_cache = TTLCache(size=200, max_weight=LIST_ROWS_MAX, weigh=len)
chapter_cache = TTLCache(size=300, max_weight=LIST_ROWS_MAX,
                         weigh=lambda v: 1 + sum(len(s["chapters"]) for s in v["sources"].values()))


class WatchedFile:
    """A file's parsed contents, read again only when it changes (looked at no more than once a second)."""

    def __init__(self, path, parse, default=None):
        self.path, self.parse, self.default = Path(path), parse, default
        self.stamp, self.checked, self.value, self.lock = None, -1.0, default, threading.Lock()

    def get(self):
        if time.monotonic() - self.checked < 1:
            return self.value
        with self.lock:
            self.checked = time.monotonic()
            try:
                st = self.path.stat()
            except OSError:
                self.stamp, self.value = None, self.default
                return self.value
            if (st.st_mtime_ns, st.st_size) != self.stamp:
                try:
                    self.value = self.parse(self.path.read_bytes())
                except (OSError, ValueError, TypeError) as e:
                    # Keep the last good contents (a file caught half-written, or a bad hand edit, must not lock
                    # everyone out); it is read again as soon as it changes.
                    log(f"[files] cannot read {self.path.name}: {type(e).__name__}; keeping what was read before")
                self.stamp = (st.st_mtime_ns, st.st_size)
            return self.value


save_json = write_json   # unique temp file, fsync, rename (retried while Windows holds the target)


# ------------------------------------------------------------- sign-in ----
# There is no sign-in here: the sphere-auth gateway signs people in (GitHub + security key) and
# vouches for them in X-Sphere-Auth. The GitHub account ids let in are the gateway's own owner list
# (allowedGithubIds in auth-spherein-space/sphere.config.json); NewsMap's ADMIN_GITHUB_IDS only when that
# file can't be read.

def _newsmap_dir():
    if os.environ.get("NEWSMAP_DIR"):
        return Path(os.environ["NEWSMAP_DIR"])
    for found in (ROOT.parent / "NewsMap", Path.home() / "Desktop" / "Infrastructure" / "NewsMap"):
        if (found / ".env").is_file():
            return found
    return Path.home() / "Desktop" / "NewsMap"


NEWSMAP_ENV = _newsmap_dir() / ".env"
SPHERE_CONFIG = Path(os.environ.get("SPHERE_AUTH_DIR") or next(
    (d for d in (ROOT.parent / "auth-spherein-space", Path.home() / "Desktop" / "Infrastructure" / "auth-spherein-space")
     if (d / "sphere.config.json").is_file()), ROOT.parent / "auth-spherein-space")) / "sphere.config.json"


def parse_env(raw):
    """Only ADMIN_GITHUB_IDS from NewsMap's .env: the rest of that file (its secrets) is never kept here."""
    for line in raw.decode("utf-8", "replace").splitlines():
        name, sep, value = line.strip().partition("=")
        if sep and name.strip() == "ADMIN_GITHUB_IDS":
            return {"ADMIN_GITHUB_IDS": value.strip().strip('"').strip("'")}
    return {}


def parse_object(raw):
    data = json.loads(raw.decode("utf-8-sig"))
    if not isinstance(data, dict):
        raise ValueError("not an object")
    return data


newsmap_env = WatchedFile(NEWSMAP_ENV, parse_env, {})
sphere_config = WatchedFile(SPHERE_CONFIG, parse_object, {})


class Gate:
    def __init__(self):
        self._ids, self._ids_from = frozenset(), None

    def allowed_ids(self):
        """The gateway's allowedGithubIds (NewsMap's ADMIN_GITHUB_IDS only when the gateway's config can't be read),
        re-read when the file changes, so editing it needs no restart."""
        config, env = sphere_config.get(), newsmap_env.get()
        if self._ids_from is None or self._ids_from[0] is not config or self._ids_from[1] is not env:
            ids = config.get("allowedGithubIds")
            if not isinstance(ids, list):
                ids = env.get("ADMIN_GITHUB_IDS", "").replace(" ", "").split(",")
            ids = (str(i) for i in ids)
            self._ids, self._ids_from = frozenset(i for i in ids if i.isascii() and i.isdigit()), (config, env)
        return self._ids

    def sphere(self, token, hostname):
        """The account the spherein.space gateway vouches for in X-Sphere-Auth on `hostname` (this site's own
        public name, never the request's Host), while it is allowed. Guest links are let in, read-only."""
        if not token:
            return None
        p = sphere_identity(token, None, guests=True, expect_host=hostname)
        if not p or str(p.get("sub")) not in self.allowed_ids():
            return None
        # A guest link is signed with the owner's id: it may read manga, never see or change the owner's AniList.
        amr = p.get("amr") if isinstance(p.get("amr"), list) else []
        return {"id": str(p["sub"]), "login": str(p.get("login") or ""), "avatar": "", "sphere": True, "guest": "guest" in amr}


# ------------------------------------------------------------- AniList ----
# Titles, covers, search, trending and lists. Adult titles are never shown, and
# light novels are left out (there are no manga chapters to read for them).

ANILIST = "https://graphql.anilist.co"
anilist_pace = Pace(1.2, limit=10)

MEDIA = """id idMal isAdult title { romaji english native } synonyms format chapters volumes status
  startDate { year } popularity averageScore genres description(asHtml: false) countryOfOrigin siteUrl
  coverImage { medium large extraLarge color } bannerImage"""


def anilist(query, variables, token=None):
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    for attempt in range(2):
        anilist_pace.wait()
        status, body = fetch(ANILIST, data={"query": query, "variables": variables}, headers=headers, timeout=15)
        if status == 429 and attempt == 0:   # AniList's per-minute limit: wait it out once
            time.sleep(4)
            continue
        break
    if token and status in (400, 401) and b"token" in body.lower():
        raise Problem(409, "NewsMap's AniList connection has expired. Reconnect AniList in NewsMap.")
    try:
        data = json.loads(body)
    except ValueError:
        raise Upstream(f"AniList answered {status}") from None
    if not isinstance(data, dict):
        raise Upstream(f"AniList answered {status} with no object")
    # A refused request (429 rate limit and the like) still carries "data" with every field null:
    # treat any error status as a failure, or callers would trip over the nulls.
    if data.get("errors") and (status >= 400 or not data.get("data")):
        if status == 404:
            raise Problem(404, "That title was not found.")
        raise Upstream(f"AniList: {str(data['errors'][0].get('message'))[:120]}")
    if status >= 400 and not data.get("data"):
        raise Upstream(f"AniList answered {status}")
    if not isinstance(data.get("data"), dict):
        raise Upstream("AniList sent no data")
    return data["data"]


COUNTRY = {"JP": "Manga", "KR": "Manhwa", "CN": "Manhua", "TW": "Manhua"}


def plain(text):
    text = re.sub(r"<br\s*/?>", "\n", text or "")
    text = re.sub(r"<[^>]+>", "", text)
    text = re.sub(r"\n{3,}", "\n\n", unescape(text))
    return text.strip()


def shape(m):
    t, cover = m.get("title") or {}, m.get("coverImage") or {}
    year = (m.get("startDate") or {}).get("year")
    return {"id": m["id"], "mal": m.get("idMal"), "adult": bool(m.get("isAdult")),
            "title": t.get("english") or t.get("romaji") or t.get("native") or "", "romaji": t.get("romaji") or "",
            "english": t.get("english") or "", "native": t.get("native") or "", "synonyms": (m.get("synonyms") or [])[:8],
            "format": m.get("format"), "chapters": m.get("chapters"), "volumes": m.get("volumes"),
            "mediaStatus": m.get("status"), "year": year, "popularity": m.get("popularity"), "score": m.get("averageScore"),
            "genres": m.get("genres") or [], "country": m.get("countryOfOrigin") or "",
            "kind": COUNTRY.get(m.get("countryOfOrigin") or "", "Manga"),
            "cover": cover.get("large") or cover.get("medium") or "", "coverLarge": cover.get("extraLarge") or cover.get("large") or "",
            "color": cover.get("color") or "", "banner": m.get("bannerImage") or "", "description": plain(m.get("description")),
            "url": m.get("siteUrl") or f"https://anilist.co/manga/{m['id']}"}


def clean(items):
    return [i for i in items if isinstance(i, dict) and not i.get("adult") and i.get("format") != "NOVEL"]


def find(q):
    """Titles by name (AniList) and by what they are about (the catalogue, sphere_search.py). The cards of both come
    in one AniList request, under the same filters."""
    def make():
        near = [i for i, _ in SEARCH.by_text(q, 24)]
        query = f"""query ($q: String{', $near: [Int]' if near else ''}) {{ Page(page: 1, perPage: 30) {{ media(search: $q, type: MANGA, sort: SEARCH_MATCH,
          isAdult: false, format_not: NOVEL) {{ {MEDIA} }} }}
          {f'near: Page(perPage: 50) {{ media(id_in: $near, type: MANGA, isAdult: false, format_not: NOVEL) {{ {MEDIA} }} }}' if near else ''} }}"""
        data = anilist(query, {"q": q, **({"near": near} if near else {})})
        about = {m["id"]: m for m in clean([shape(m) for m in (data.get("near") or {}).get("media") or []])}
        return sphere_search.blend(q, clean([shape(m) for m in data["Page"]["media"]]), [about[i] for i in near if i in about])
    return cache.get(("find", q.lower()), 900, make)


BROWSE_SORT = {"trending": "TRENDING_DESC", "popular": "POPULARITY_DESC", "top": "SCORE_DESC", "new": "START_DATE_DESC"}


def browse(sort, country, page=1):
    def make():
        args = [f"sort: [{BROWSE_SORT[sort]}, POPULARITY_DESC]", "type: MANGA", "isAdult: false", "format_not: NOVEL"]
        if country:
            args.append(f"countryOfOrigin: {country}")
        if sort == "new":
            args += ["status_in: [RELEASING, FINISHED]", "popularity_greater: 2000"]
        if sort == "top":
            args.append("popularity_greater: 5000")
        query = f"query ($p: Int) {{ Page(page: $p, perPage: 40) {{ pageInfo {{ hasNextPage }} media({', '.join(args)}) {{ {MEDIA} }} }} }}"
        data = anilist(query, {"p": page})["Page"]
        return {"items": clean([shape(m) for m in data["media"]]), "more": data["pageInfo"]["hasNextPage"]}
    return cache.get(("browse", sort, country, page), 1800, make)


SMALL = "id type format isAdult startDate { year } averageScore title { romaji english } coverImage { medium large }"
INFO_EXTRA = f"""staff(perPage: 6, sort: RELEVANCE) {{ edges {{ role node {{ name {{ full }} }} }} }}
  relations {{ edges {{ relationType node {{ {SMALL} }} }} }}
  recommendations(sort: RATING_DESC, perPage: 14) {{ nodes {{ mediaRecommendation {{ {SMALL} }} }} }}"""
MORE_LIKE_THIS = 20   # titles in the row: AniList's recommendations (up to 14), then the nearest in meaning
RELATION_ORDER = ["PREQUEL", "SEQUEL", "PARENT", "SIDE_STORY", "SPIN_OFF", "ALTERNATIVE", "ADAPTATION", "SUMMARY", "OTHER"]


def small(m, kind=""):
    t, c = m.get("title") or {}, m.get("coverImage") or {}
    return {"id": m["id"], "title": t.get("english") or t.get("romaji") or "", "format": m.get("format"), "type": m.get("type"),
            "year": (m.get("startDate") or {}).get("year"), "score": m.get("averageScore"),
            "cover": c.get("large") or c.get("medium") or "", "kind": kind}


def info(anilist_id):
    """One title, with its related titles, and AniList's recommendations followed by the titles nearest in meaning."""
    def make():
        near = SEARCH.like(anilist_id, 30)
        data = anilist(f"""query ($id: Int{', $near: [Int]' if near else ''}) {{ Media(id: $id, type: MANGA) {{ {MEDIA} {INFO_EXTRA} }}
          {f'near: Page(perPage: 50) {{ media(id_in: $near, type: MANGA, isAdult: false, format_not: NOVEL) {{ {SMALL} }} }}' if near else ''} }}""",
                       {"id": anilist_id, **({"near": near} if near else {})})
        raw = data.get("Media")
        if not raw or raw.get("isAdult"):
            raise Problem(404, "That title was not found.")
        m = shape(raw)
        edges = [e for e in (raw.get("relations") or {}).get("edges") or []
                 if e.get("node") and e["node"].get("type") == "MANGA" and not e["node"].get("isAdult") and e["node"].get("format") != "NOVEL"]
        edges.sort(key=lambda e: RELATION_ORDER.index(e["relationType"]) if e["relationType"] in RELATION_ORDER else 99)
        m["related"] = [small(e["node"], e["relationType"].replace("_", " ").title()) for e in edges][:16]
        m["recommended"] = [small(n["mediaRecommendation"]) for n in (raw.get("recommendations") or {}).get("nodes") or []
                            if n.get("mediaRecommendation") and not n["mediaRecommendation"].get("isAdult")][:14]
        shown = {i["id"] for i in m["related"] + m["recommended"]} | {m["id"]}
        about = {n["id"]: small(n) for n in (data.get("near") or {}).get("media") or []
                 if not n.get("isAdult") and n.get("format") != "NOVEL"}
        m["recommended"] += [about[i] for i in near if i in about and i not in shown][:MORE_LIKE_THIS - len(m["recommended"])]
        staff = {}
        for e in (raw.get("staff") or {}).get("edges") or []:
            role, name = (e.get("role") or "").split(" (")[0], ((e.get("node") or {}).get("name") or {}).get("full")
            if name:
                staff.setdefault(name, role)
        m["authors"] = [{"name": k, "role": v} for k, v in staff.items()][:4]
        return m
    return cache.get(("info", anilist_id), 3600, make)


def media_batch(ids):
    """{id: shaped media} for up to 50 AniList ids (covers for MangaDex's latest chapters)."""
    ids = list(dict.fromkeys(ids))[:50]
    if not ids:
        return {}
    query = f"query ($ids: [Int]) {{ Page(perPage: 50) {{ media(id_in: $ids, type: MANGA) {{ {MEDIA} }} }} }}"
    return {m["id"]: shape(m) for m in anilist(query, {"ids": ids})["Page"]["media"]}


# ---------------------------------------------------- AniList account ----
# The AniList account connected in NewsMap (its data/anilist.json, sealed with
# Windows DPAPI for this Windows account, which this server runs as too). The
# token never leaves this process; the account's name is never sent to the page.

# In the cluster the same account comes as plain JSON from the secret manga-anilist (MANGAVIEWER_ANILIST_FILE),
# written there by the cutover script (scripts/cutover-manga.ps1 in sphere-server/k8s).
ANILIST_FILE = Path(os.environ.get("MANGAVIEWER_ANILIST_FILE") or NEWSMAP_ENV.parent / "data" / "anilist.json")
account_cache = {"mtime": None, "account": None}


def _dpapi_open(data):
    import ctypes
    from ctypes import wintypes

    class Blob(ctypes.Structure):
        _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]
    buf = ctypes.create_string_buffer(data, len(data))
    inp, out = Blob(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char))), Blob()
    if not ctypes.windll.crypt32.CryptUnprotectData(ctypes.byref(inp), None, None, None, None, 0, ctypes.byref(out)):
        raise OSError("DPAPI could not open NewsMap's AniList file")
    try:
        return ctypes.string_at(out.pbData, out.cbData)
    finally:
        ctypes.windll.kernel32.LocalFree(out.pbData)


def anilist_account():
    """{accessToken, user} of NewsMap's connected AniList account, or None."""
    try:
        mtime = ANILIST_FILE.stat().st_mtime
    except OSError:
        return None
    if account_cache["mtime"] != mtime:
        account = None
        try:
            raw = json.loads(ANILIST_FILE.read_text(encoding="utf-8"))
            if isinstance(raw, dict) and isinstance(raw.get("dpapi"), str):
                raw = json.loads(_dpapi_open(base64.b64decode(raw["dpapi"])).decode("utf-8"))
            if isinstance(raw, dict) and raw.get("accessToken") and (raw.get("user") or {}).get("id"):
                account = raw
        except (OSError, ValueError) as e:
            log(f"[anilist] cannot read NewsMap's AniList account: {type(e).__name__}")
        account_cache.update(mtime=mtime, account=account)
    account = account_cache["account"]
    if account and isinstance(account.get("expiresAt"), str):
        try:
            if datetime.fromisoformat(account["expiresAt"].replace("Z", "+00:00")).timestamp() < time.time():
                return None
        except ValueError:
            pass
    return account


def anilist_as_user(query, variables):
    account = anilist_account()
    if not account:
        raise Problem(409, "AniList is not connected in NewsMap.")
    return anilist(query, variables, account["accessToken"])


def reading(force=False):
    """The AniList Reading list (Rereading counts too), newest first, with the latest chapter each source has."""
    account = anilist_account()
    if not account:
        return {"connected": False, "entries": []}
    data = cache.get(("reading", account["user"]["id"]), 300, lambda: _reading(account), force)
    latest = latest_of(data["entries"])
    entries = [{**e, "latest": latest.get(str(e["id"]))} for e in data["entries"]]
    warm_later([e for e in entries if e["mediaStatus"] != "NOT_YET_RELEASED"])
    return {"connected": True, "entries": entries}


def _reading(account):
    query = f"""query ($u: Int) {{ MediaListCollection(userId: $u, type: MANGA, status_in: [CURRENT, REPEATING]) {{
      lists {{ entries {{ status progress progressVolumes updatedAt media {{ {MEDIA} }} }} }} }} }}"""
    data = anilist_as_user(query, {"u": account["user"]["id"]})
    entries, seen = [], set()
    for lst in (data.get("MediaListCollection") or {}).get("lists") or []:
        for e in lst.get("entries") or []:
            m = e.get("media")
            if m and not m.get("isAdult") and m["id"] not in seen:
                seen.add(m["id"])
                entries.append({**shape(m), "status": e["status"], "progress": e.get("progress") or 0,
                                "updatedAt": e.get("updatedAt") or 0})
    entries.sort(key=lambda e: -e["updatedAt"])
    return {"entries": entries}


LIST_STATUSES = ("CURRENT", "PLANNING", "COMPLETED", "PAUSED", "DROPPED")
LIST_MEDIA = "id isAdult title { romaji english native } format chapters volumes status startDate { year } averageScore coverImage { medium large extraLarge color } countryOfOrigin"


def all_lists(force=False):
    """Every status of the connected AniList account's manga list (Rereading counts as Reading)."""
    account = anilist_account()
    if not account:
        return {"connected": False, "lists": {s: [] for s in LIST_STATUSES}}
    data = cache.get(("lists", account["user"]["id"]), 300, lambda: _all_lists(account), force)
    latest = latest_of(data["lists"]["CURRENT"])
    for e in data["lists"]["CURRENT"]:
        e["latest"] = latest.get(str(e["id"]))
    return data


def _all_lists(account):
    query = f"""query ($u: Int) {{ MediaListCollection(userId: $u, type: MANGA) {{
      lists {{ entries {{ status progress score(format: POINT_10_DECIMAL) updatedAt media {{ {LIST_MEDIA} }} }} }} }} }}"""
    data = anilist_as_user(query, {"u": account["user"]["id"]})
    out, seen = {s: [] for s in LIST_STATUSES}, set()
    for lst in (data.get("MediaListCollection") or {}).get("lists") or []:
        for e in lst.get("entries") or []:
            m = e.get("media")
            status = "CURRENT" if e.get("status") == "REPEATING" else e.get("status")
            if not m or m.get("isAdult") or status not in out or (status, m["id"]) in seen:
                continue
            seen.add((status, m["id"]))
            item = shape(m)
            out[status].append({k: item[k] for k in ("id", "title", "format", "chapters", "volumes", "mediaStatus", "year",
                                                     "score", "cover", "coverLarge", "color", "kind")}
                               | {"progress": e.get("progress") or 0, "mine": e.get("score") or 0, "updatedAt": e.get("updatedAt") or 0})
    for items in out.values():
        items.sort(key=lambda e: -e["updatedAt"])
    return {"connected": True, "lists": out}


CHAPTER_SLACK = 50   # the sources' latest chapter can lag a little behind the one being read (another source)


def mark_read(media_id, chapter, at=None):
    """Move AniList progress up to this chapter (never down). Planned, paused or dropped titles become
    Reading; reaching the last chapter of a finished title makes it Completed. `at` (ms) is when it was finished:
    one sent late (the device was offline) changes nothing when progress was set by hand after it."""
    if not isinstance(chapter, int) or isinstance(chapter, bool) or not 0 < chapter <= 100000:
        raise Problem(400, "Invalid chapter")
    q = "query ($m: Int) { Media(id: $m, type: MANGA) { chapters status mediaListEntry { status progress } } }"
    media = anilist_as_user(q, {"m": media_id}).get("Media")
    if not media:
        raise Problem(404, "That title was not found.")
    entry = media.get("mediaListEntry") or {}
    progress, current = entry.get("progress") or 0, entry.get("status")
    was = {"was": progress, "wasStatus": current}
    if progress >= chapter or (at and at < (PROGRESS_SETS.get(str(media_id)) or {}).get("at", 0)):
        return {"progress": progress, "status": current, "changed": False}
    total = media.get("chapters")
    if isinstance(total, int) and total > 0:
        # A source can number an extra (epilogue, special) past AniList's count: progress stops at the count.
        chapter = min(chapter, total)
        if progress >= chapter:
            return {"progress": progress, "status": current, "changed": False}
    else:
        # No count yet (still releasing): no further than a little past the latest chapter a source listed.
        try:
            latest = chapter_number(((sources.get(str(media_id)) or {}).get("latest") or {}).get("n"))
        except Problem:
            latest = None
        if latest is not None and chapter > latest + CHAPTER_SLACK:
            raise Problem(400, "That chapter is past the latest one the sources list.")
    if total and chapter >= total and media.get("status") in ("FINISHED", "CANCELLED"):
        status = "COMPLETED"
    elif current == "REPEATING":
        status = "REPEATING"
    else:
        status = "CURRENT"
    if DRY_RUN:
        log(f"[anilist] dry run: would set {media_id} to chapter {chapter} ({status}; was {progress}, {current or 'not listed'})")
        return {"progress": chapter, "status": status, "changed": True, "dry": True, **was}
    saved = save_entry(media_id, progress=chapter, status=status)
    log(f"[anilist] marked {media_id} chapter {chapter} ({saved.get('status')})")
    return {"progress": saved.get("progress"), "status": saved.get("status"), "changed": True, **was}


def save_entry(media_id, **fields):
    """SaveMediaListEntry with these fields (progress, status, scoreRaw), then the cached lists are dropped."""
    types = {"progress": "Int", "status": "MediaListStatus", "scoreRaw": "Int"}
    args = ", ".join(f"${k}: {types[k]}" for k in fields)
    sets = ", ".join(f"{k}: ${k}" for k in fields)
    mutation = f"mutation ($m: Int, {args}) {{ SaveMediaListEntry(mediaId: $m, {sets}) {{ progress status score(format: POINT_10_DECIMAL) }} }}"
    saved = anilist_as_user(mutation, {"m": media_id, **fields})["SaveMediaListEntry"]
    if account := anilist_account():
        cache.drop(("reading", account["user"]["id"]), ("lists", account["user"]["id"]))
    return saved


SET_STATUSES = ("CURRENT", "PLANNING", "COMPLETED", "PAUSED", "DROPPED", "REPEATING")


def valid_media_id(value):
    if not isinstance(value, int) or isinstance(value, bool) or not 0 < value < 10**9:
        raise Problem(400, "Unknown title")
    return value


def set_progress(media_id, chapter, status=None):
    """Sets AniList progress to exactly this chapter, up or down ("read up to here", and undoing a change).
    `status`, when given, is put back as it was (an undo); otherwise it follows the same rules as mark_read."""
    if not isinstance(chapter, int) or isinstance(chapter, bool) or not 0 <= chapter <= 100000:
        raise Problem(400, "Invalid chapter")
    if status is not None and status not in SET_STATUSES:
        raise Problem(400, "Invalid status")
    q = "query ($m: Int) { Media(id: $m, type: MANGA) { chapters status mediaListEntry { status progress } } }"
    media = anilist_as_user(q, {"m": media_id}).get("Media")
    if not media:
        raise Problem(404, "That title was not found.")
    entry = media.get("mediaListEntry") or {}
    progress, current, total = entry.get("progress") or 0, entry.get("status"), media.get("chapters")
    if isinstance(total, int) and total > 0:
        chapter = min(chapter, total)
    if status is None:
        if total and chapter >= total and media.get("status") in ("FINISHED", "CANCELLED"):
            status = "COMPLETED"
        elif current == "REPEATING":
            status = "REPEATING"
        elif chapter == 0 and current in (None, "PLANNING"):
            status = "PLANNING"
        else:
            status = "CURRENT"
    was = {"was": progress, "wasStatus": current}
    if chapter == progress and status == current:
        if not DRY_RUN:
            PROGRESS_SETS.put(str(media_id), {"at": _now_ms()})
        return {"progress": progress, "status": current, "changed": False, **was}
    if DRY_RUN:
        log(f"[anilist] dry run: would set {media_id} to exactly chapter {chapter} ({status}; was {progress}, {current or 'not listed'})")
        return {"progress": chapter, "status": status, "changed": True, "dry": True, **was}
    saved = save_entry(media_id, progress=chapter, status=status)
    PROGRESS_SETS.put(str(media_id), {"at": _now_ms()})
    log(f"[anilist] set {media_id} to chapter {chapter} ({saved.get('status')}; was {progress})")
    return {"progress": saved.get("progress"), "status": saved.get("status"), "changed": True, **was}


def set_score(media_id, score):
    """The owner's own score (0 to 10, in halves; 0 clears it) for a title already on one of their lists."""
    if isinstance(score, bool) or not isinstance(score, (int, float)) or not 0 <= score <= 10 or (score * 2) != int(score * 2):
        raise Problem(400, "A score is 0 to 10, in steps of 0.5.")
    q = "query ($m: Int) { Media(id: $m, type: MANGA) { mediaListEntry { status } } }"
    media = anilist_as_user(q, {"m": media_id}).get("Media")
    if not media:
        raise Problem(404, "That title was not found.")
    if not media.get("mediaListEntry"):
        raise Problem(409, "Add the title to a list before scoring it.")
    raw = int(round(score * 10))
    if DRY_RUN:
        log(f"[anilist] dry run: would score {media_id} {score}")
        return {"score": score, "changed": True, "dry": True}
    saved = save_entry(media_id, scoreRaw=raw)
    log(f"[anilist] scored {media_id} {saved.get('score')}")
    return {"score": saved.get("score") or 0, "changed": True}


# ------------------------------------------------------------ sources ----
# Which MangaDex / Weeb Central title an AniList id is, kept in PostgreSQL
# (table sources: al id -> {md, wc, md_at, wc_at, pick, latest}; sources.json before 2026-12-09).

DB = sphere_pg.Db("manga", ROOT, [sphere_pg.kv_table_sql("sources"), sphere_pg.kv_table_sql("image_hosts"),
                                   sphere_pg.kv_table_sql("page_reports"), sphere_pg.kv_table_sql("places"),
                                   sphere_pg.kv_table_sql("history"), sphere_pg.kv_table_sql("alerts"),
                                   sphere_pg.kv_table_sql("search_state"), sphere_pg.kv_table_sql("picks"),
                                   sphere_pg.kv_table_sql("progress_sets")],
                  lambda text: Problem(503, text), log, STATE)
sources = sphere_pg.KV(DB, "sources", "sources.json")
SEARCH = sphere_search.Search(DB, log)   # find by meaning, "More like this"; quietly nothing without its tables


def _record_error(sql, params):
    if not DB.ready.is_set():
        raise ConnectionError("not ready")
    with DB.pool.connection(timeout=3) as c:
        c.execute(sql, params or None)


# Unhandled errors and 500s, one row per distinct problem in the table sphere_errors (sphere_errors.py).
ERRORS = Errors("manga", _record_error if DB.pool else None, build=build_info(ROOT).get("commit"), root=ROOT,
                spool=STATE / "errors.spool")
ERROR_ROUTES = {f"/api/{name}" for name in (
    "browse", "chapters", "find", "history", "info", "lists", "me", "pages", "pick", "place", "places", "places/clear",
    "progress", "read", "reading", "score", "updates")} | {"/", "/login", "/img", "/healthz", "/livez", "/csp-report"}


def latest_of(entries):
    """{al id: latest} for these entries, in one query."""
    found = sources.get_many([str(e["id"]) for e in entries])
    return {k: (v or {}).get("latest") for k, v in found.items()}
MATCH_KEEP = 14 * 86400
UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
ULID = re.compile(r"[0-9A-HJKMNP-TV-Z]{26}")
source_pool = ThreadPoolExecutor(max_workers=8, thread_name_prefix="source")


def simple(text):
    return re.sub(r"[^a-z0-9]+", "", unescape(str(text)).lower())


def chapter_number(text):
    try:
        n = float(text)
    except (TypeError, ValueError):
        return None
    return n if 0 <= n < 100000 else None


def label_of(n):
    return None if n is None else (str(int(n)) if n == int(n) else f"{n:g}")


# ---- MangaDex ----
MANGADEX = "https://api.mangadex.org"
md_pace = Pace(4)
MD_RATINGS = ["safe", "suggestive", "erotica"]


def md_get(path, params=None):
    md_pace.wait()
    status, body = fetch(MANGADEX + path, params, timeout=20)
    if status == 429:
        time.sleep(2)
        md_pace.wait()
        status, body = fetch(MANGADEX + path, params, timeout=20)
    if status == 404:
        raise Problem(404, "MangaDex does not have that.")
    if status >= 400:
        raise Upstream(f"MangaDex answered {status}")
    try:
        return json.loads(body)
    except ValueError:
        raise Upstream("MangaDex sent no JSON") from None


def md_item(m):
    a = m.get("attributes") or {}
    titles = a.get("title") or {}
    title = titles.get("en") or next(iter(titles.values()), "")
    alts = [v for t in a.get("altTitles") or [] for v in t.values()]
    return {"id": m["id"], "title": title, "alts": alts[:20], "al": str((a.get("links") or {}).get("al") or ""),
            "year": a.get("year"), "status": a.get("status"), "last": a.get("lastChapter") or ""}


def md_match(al_id, titles):
    """(match, candidates): the MangaDex title whose AniList link is this id, else one with exactly this name."""
    candidates, seen = [], set()
    for title in titles:
        data = md_get("/manga", {"title": title, "limit": 10, "contentRating[]": MD_RATINGS, "order[relevance]": "desc"})
        for m in data.get("data") or []:
            if m["id"] not in seen:
                seen.add(m["id"])
                candidates.append(md_item(m))
        hit = next((c for c in candidates if c["al"] == str(al_id)), None)
        if hit:
            return hit, candidates
    wanted = {simple(t) for t in titles}
    hit = next((c for c in candidates if not c["al"] and wanted & {simple(x) for x in [c["title"], *c["alts"]]}), None)
    return hit, candidates


def md_chapters(manga_id):
    return list_cache.get(("md", manga_id), 600, lambda: _md_chapters(manga_id))


def _md_chapters(manga_id):
    """English chapters MangaDex itself hosts, one row per chapter (see one_per_chapter)."""
    raw, offset, total = [], 0, None
    while total is None or offset < min(total, 5000):
        data = md_get(f"/manga/{manga_id}/feed", {
            "translatedLanguage[]": ["en"], "limit": 500, "offset": offset, "order[chapter]": "asc",
            "includes[]": ["scanlation_group"], "contentRating[]": MD_RATINGS,
            "includeExternalUrl": 0, "includeFuturePublishAt": 0, "includeEmptyPages": 0})
        raw += data.get("data") or []
        total, offset = data.get("total") or 0, offset + 500
    rows = []
    for c in raw:
        a = c.get("attributes") or {}
        if a.get("externalUrl") or not a.get("pages"):
            continue
        group = next(((r.get("attributes") or {}).get("name") for r in c.get("relationships") or []
                      if r.get("type") == "scanlation_group" and r.get("attributes")), "") or ""
        rows.append({"id": c["id"], "n": chapter_number(a.get("chapter")), "title": short_title(a.get("title")), "group": group,
                     "date": a.get("readableAt") or a.get("publishAt") or "", "pages": a.get("pages") or 0, "vol": a.get("volume") or ""})
    return one_per_chapter(rows)


def short_title(text):
    """A chapter's title: what one without a number is marked read by, so short and plain enough to be kept."""
    return CONTROL.sub("", text or "").strip()[:110].strip()


def best_by(rows, key):
    """One row per key(row), in first-seen order: the group with the most chapters wins, then the newest upload."""
    weight, best = {}, {}
    for r in rows:
        weight[r["group"]] = weight.get(r["group"], 0) + 1
    for r in rows:
        k = key(r)
        old = best.get(k)
        if not old or (weight[r["group"]], r["date"]) > (weight[old["group"]], old["date"]):
            best[k] = r
    return best


def restarts(rows):
    """True when the chapter numbers start again in each volume (anthologies, some older series). MangaDex has a flag
    for this but nobody sets it, so it is read from the numbers. A volume starts over when it begins at the title's
    first number, has no large gaps and shares half of its numbers with an earlier one. Files put under the wrong volume
    can look like that too, and a title split by mistake tells AniList wrong numbers. So it takes one group that itself
    did two such volumes, or at least two later volumes, and half of them all, that start over."""
    volumes, groups = {}, {}
    for r in rows:
        vol = chapter_number(r["vol"])
        if vol is not None and r["n"] is not None and r["n"] >= 1:
            volumes.setdefault(vol, set()).add(int(r["n"]))
            groups.setdefault(r["group"], {}).setdefault(vol, set()).add(int(r["n"]))
    if len(volumes) < 2:
        return False
    first = min(min(v) for v in volumes.values())

    def starting_over(by_volume, shared):
        found = [by_volume[v] for v in sorted(by_volume)]
        return sum(min(b) == first and 2 * len(b) > max(b) - first
                   and any(len(a & b) >= max(shared, min(len(a), len(b)) / 2) for a in found[:i])
                   for i, b in enumerate(found))
    return starting_over(volumes, 1) >= max(2, (len(volumes) - 1) / 2) or any(starting_over(g, 2) for g in groups.values())


OLD_MARKS_UNTIL = "2026-12-26"   # until then a chapter of such a title was marked read by its bare number


def one_per_chapter(rows):
    """The rows a reader sees: one per chapter number. Where numbers restart in each volume it is one per volume and
    number, in reading order, and each row also has:
      key   what it is marked read by ("v2:3"; elsewhere the number does),
      abs   its number counted through the volumes, which is what AniList's progress means,
      old   on the one row a bare number marked read before stands for."""
    if not restarts(rows):
        return list(best_by(rows, lambda r: r["n"] if r["n"] is not None else r["id"]).values())
    number = lambda text: 1e9 if chapter_number(text) is None else chapter_number(text)  # noqa: E731
    out = sorted((dict(r) for r in best_by(rows, lambda r: (r["vol"], r["n"]) if r["n"] is not None else r["id"]).values()),
                 key=lambda r: (number(r["vol"]), r["vol"], r["n"] is None, r["n"] or 0))
    whole = 0
    for r in out:
        if r["n"] is None:
            continue
        r["key"] = f"v{r['vol']}:{label_of(r['n'])}"
        if r["n"] >= 1 and r["n"] == int(r["n"]):
            whole += 1
            r["abs"] = whole
        else:   # an extra (0, 3.5) comes after the chapter before it and does not count as one
            r["abs"] = whole + (r["n"] % 1 or 0.5)
    # A bare number stood for the row the old list showed; in a title that began to restart later, for its first one.
    shown = best_by([r for r in rows if r["n"] is not None and r["date"] < OLD_MARKS_UNTIL], lambda r: r["n"])
    for r in sorted((r for r in rows if r["n"] is not None), key=lambda r: r["date"]):
        shown.setdefault(r["n"], r)
    for r in out:
        if r["n"] is not None and shown[r["n"]]["vol"] == r["vol"]:
            r["old"] = label_of(r["n"])
    return out


def counted(row):
    """A chapter's number as AniList counts it."""
    return row.get("abs", row["n"])


def md_pages(chapter_id, saver=False):
    data = md_get(f"/at-home/server/{chapter_id}")
    ch, base = data.get("chapter") or {}, data.get("baseUrl") or ""
    if not base.startswith("https://") or not ch.get("hash"):
        raise Upstream("MangaDex@Home gave no server")
    full = [f"{base}/data/{ch['hash']}/{quote(f)}" for f in ch.get("data") or []]
    small_ = [f"{base}/data-saver/{ch['hash']}/{quote(f)}" for f in ch.get("dataSaver") or []]
    return {"pages": small_ if saver and small_ else full, "thumbs": small_ or full, "expires": int(time.time()) + 600}


def md_updates():
    """MangaDex's newest English chapters, one per title that has an AniList link."""
    def make():
        data = md_get("/chapter", {"translatedLanguage[]": ["en"], "limit": 100, "order[readableAt]": "desc",
                                   "includes[]": ["manga"], "contentRating[]": ["safe", "suggestive"], "includeExternalUrl": 0,
                                   "includeFuturePublishAt": 0, "includeEmptyPages": 0})
        found = {}
        for c in data.get("data") or []:
            manga = next((r for r in c.get("relationships") or [] if r.get("type") == "manga" and r.get("attributes")), None)
            al = str((((manga or {}).get("attributes") or {}).get("links") or {}).get("al") or "")
            if al.isdigit() and int(al) not in found:
                a = c.get("attributes") or {}
                found[int(al)] = {"chapter": label_of(chapter_number(a.get("chapter"))), "at": a.get("readableAt") or ""}
        media = media_batch(list(found)[:50])
        return [{**media[i], **found[i]} for i in found if i in media and media[i]["format"] != "NOVEL" and not media[i]["adult"]][:30]
    return cache.get("md-updates", 900, make)


# ---- the search catalogue ----
# What "find by meaning" knows: MangaDex's ten thousand most followed safe and suggestive titles that link to AniList
# (AniList's terms forbid collecting its data, so it is only asked for the cards of what was found). Made by a weekly
# job of its own (server.py --catalogue); a page a second, one database connection, and a run that was stopped goes on
# where it was.
CATALOGUE_TITLES = 10_000   # as far as MangaDex lets one listing be paged
CATALOGUE_STATE = sphere_pg.KV(DB, "search_state")


def catalogue_item(m, position):
    """A MangaDex record as a catalogue row, or None when it has no AniList id."""
    a = m.get("attributes") or {}
    al = str((a.get("links") or {}).get("al") or "")
    return {"id": int(al), "position": position, **sphere_search.mangadex_text(a)} if digits(al) else None


def catalogue_page(offset, waits=(5, 30, 120)):
    """A hundred MangaDex records, most followed first; a refused or failed page is asked for again a few times."""
    for wait in (*waits, None):
        try:
            return md_get("/manga", {"limit": 100, "offset": offset, "order[followedCount]": "desc",
                                     "contentRating[]": ["safe", "suggestive"]}).get("data") or []
        except (Problem, Upstream) as e:
            if wait is None:
                raise
            log(f"[search] MangaDex page at {offset}: {e}; again in {wait} s")
            time.sleep(wait)


def build_catalogue(titles=CATALOGUE_TITLES, rest=1.0):
    """Reads the catalogue from MangaDex and makes the vectors that are missing. Returns what it did."""
    if not DB.enabled or not DB.ready.wait(timeout=60):
        raise SystemExit(f"no database ({DB.problem or 'not configured'})")
    with sphere_pg.psycopg.connect(DB.direct_url, autocommit=True, connect_timeout=5, application_name="manga-catalogue") as c:
        c.execute("set statement_timeout = '60s'")
        if not c.execute("select pg_try_advisory_lock(%s, 2)", (DB.lock_id & 0x7FFFFFFF,)).fetchone()[0]:
            raise SystemExit("another catalogue run is going on")
        if not SEARCH.setup(c):
            raise SystemExit("the database has no extension vector (the Database resource in the k8s kit)")
        now = c.execute("select extract(epoch from now())::float8").fetchone()[0]
        state = CATALOGUE_STATE.get("crawl") or {}
        if now - state.get("began", 0) > 86400:   # a run stopped less than a day ago goes on, else a new one
            state = {"began": now, "next": 0}
        for offset in range(state["next"], titles, 100):
            found = catalogue_page(offset)
            items = {}
            for n, m in enumerate(found):   # the first (most followed) record of an AniList title stands for it
                if (item := catalogue_item(m, offset + n)) and item["id"] not in items:
                    items[item["id"]] = item
            earlier = {r[0] for r in c.execute("select id from catalog where id = any(%s) and position < %s and "
                                               "updated_at >= to_timestamp(%s)", (list(items), offset, state["began"]))}
            SEARCH.store(c, [i for i in items.values() if i["id"] not in earlier])
            state["next"] = offset + 100
            CATALOGUE_STATE.put("crawl", state)
            if len(found) < 100:
                break
            time.sleep(rest)
        CATALOGUE_STATE.put("crawl", {})
        done = {"vectors": SEARCH.build(c),
                "titles": c.execute("select count(*) from search_vectors").fetchone()[0]}
    log(f"[search] catalogue: {json.dumps(done)}")
    return done


# ---- Weeb Central ----
WEEB = "https://weebcentral.com"
wc_pace = Pace(3)
class SharedHosts:
    """Hosts a Weeb Central chapter pointed at: the only ones /img fetches for it. Kept in PostgreSQL too (table
    image_hosts, {"at": unix time}), so the copy that serves /img knows a host another copy's /api/pages saw.
    A host not seen in a chapter for HOST_KEEP is no longer allowed, and a miss is remembered for a minute, so
    made-up hosts in /img cost no database query each."""

    HOST_KEEP = 30 * 86400
    REFRESH = 86400   # how often a host still in use has its time written again
    MISS_KEEP = 60

    def __init__(self):
        self.known, self.miss, self.kv = {}, {}, sphere_pg.KV(DB, "image_hosts")

    def add(self, host):
        now = time.time()
        if not plain_host(host) or now - self.known.get(host, 0) < self.REFRESH:
            return
        self.known[host] = now
        self.miss.pop(host, None)
        try:
            self.kv.put(host, {"at": int(now)})
        except Problem:
            pass

    def __contains__(self, host):
        now = time.time()
        if now - self.known.get(host, 0) < self.HOST_KEEP:
            return True
        if not host or now - self.miss.get(host, 0) < self.MISS_KEEP:
            return False
        try:
            row = self.kv.get(host)
        except Problem:
            return False   # no database: not cached as a miss, asked again next time
        at = row.get("at") if isinstance(row, dict) else None
        if isinstance(at, (int, float)) and now - at < self.HOST_KEEP:
            self.known[host] = at
            return True
        if len(self.miss) > 2000:
            self.miss.clear()
        self.miss[host] = now
        return False


wc_image_hosts = SharedHosts()
WC_SERIES = re.compile(r'href="https://weebcentral\.com/series/([0-9A-Z]{26})/([^"/]*)"')


def wc_get(path, params=None):
    wc_pace.wait()
    status, body = fetch(WEEB + path, params, headers={"User-Agent": BROWSER_UA, "Accept": "text/html,*/*"}, timeout=25)
    if status >= 400:
        raise Upstream(f"Weeb Central answered {status}")
    return body.decode("utf-8", "replace")


def wc_search(title):
    html = wc_get("/search/data", {"author": "", "text": title, "sort": "Best Match", "order": "Descending", "official": "Any",
                                   "anime": "Any", "adult": "Any", "display_mode": "Full Display"})
    found, seen = [], set()
    for block in html.split("<article class=\"bg-base-300")[1:]:
        m = WC_SERIES.search(block)
        if not m or m[1] in seen:
            continue
        seen.add(m[1])
        name = re.search(r'alt="(.*?) cover"', block)
        found.append({"id": m[1], "slug": m[2], "title": unescape(name[1]) if name else m[2].replace("-", " ")})
    return found[:8]


def wc_series_anilist(series_id):
    html = wc_get(f"/series/{series_id}")
    m = re.search(r"anilist\.co/manga/(\d+)", html)
    return m[1] if m else ""


def wc_match(al_id, titles):
    candidates, seen, checked = [], set(), 0
    for title in titles:
        for c in wc_search(title):
            if c["id"] not in seen:
                seen.add(c["id"])
                candidates.append(c)
        # The series page links to AniList: look at the best few results until one is this title.
        for c in candidates:
            if "al" not in c and checked < 5:
                checked += 1
                c["al"] = wc_series_anilist(c["id"])
                if c["al"] == str(al_id):
                    return c, candidates
    wanted = {simple(t) for t in titles}
    hit = next((c for c in candidates if not c.get("al") and simple(c["title"]) in wanted), None)
    return hit, candidates


WC_ROW = re.compile(r'<a href="https://weebcentral\.com/chapters/([0-9A-Z]{26})"(.*?)</a>', re.S)


def wc_chapters(series_id):
    return list_cache.get(("wc", series_id), 600, lambda: _wc_chapters(series_id))


def _wc_chapters(series_id):
    html = wc_get(f"/series/{series_id}/full-chapter-list")
    rows = []
    for m in WC_ROW.finditer(html.replace('href="/chapters/', 'href="https://weebcentral.com/chapters/')):
        body = m[2]
        name = re.search(r'<span class="">([^<]+)</span>', body)
        name = unescape(name[1]).strip() if name else ""
        num = re.search(r"(\d+(?:\.\d+)?)\s*$", name)
        when = re.search(r'datetime="([^"]+)"', body)
        n = chapter_number(num[1]) if num else None
        rows.append({"id": m[1], "n": n, "title": "" if re.fullmatch(r"(Chapter|Episode)\s*[\d.]+", name) else short_title(name),
                     "group": "", "date": when[1] if when else "", "pages": 0, "vol": ""})
    rows.reverse()   # the site lists the newest first
    # "Prologue 3" beside a "Chapter 3" is not chapter 3: it goes by its name, and AniList is not told a number.
    plain_numbers = {r["n"] for r in rows if not r["title"]}
    for r in rows:
        if r["title"] and r["n"] in plain_numbers:
            r["n"] = None
    return rows


def wc_pages(chapter_id):
    html = wc_get(f"/chapters/{chapter_id}/images", {"is_prev": "False", "current_page": "1", "reading_style": "long_strip"})
    pages = [unescape(u) for u in re.findall(r'<img\s+src="(https://[^"]+)"[^>]*\salt="Page \d+"', html)]
    if not pages:
        raise Upstream("Weeb Central gave no pages")
    for u in pages:
        wc_image_hosts.add((urlsplit(u).hostname or "").lower())
    return {"pages": pages, "thumbs": pages, "expires": int(time.time()) + 3600}


# ---- both ----

def check_pick(kind, al_id, pick):
    """A title chosen by hand must not be one that belongs to another AniList entry, nor (MangaDex) one rated
    pornographic: the pick only says which source title this AniList id is, it is no way around those rules."""
    def make():
        if kind == "md":
            a = (md_get(f"/manga/{pick}").get("data") or {}).get("attributes") or {}
            if a.get("contentRating") not in MD_RATINGS:
                raise Problem(404, "That MangaDex title cannot be read here.")
            linked = str((a.get("links") or {}).get("al") or "")
        else:
            linked = wc_series_anilist(pick)
        if linked and linked != str(al_id):
            raise Problem(404, "That title belongs to another AniList entry.")
        return True
    return cache.get(("pick", kind, pick, al_id), 86400, make)


# The title picked by hand at a source, and the source preferred ("src"), per AniList id: the owner's choice, the same
# on every device. Table picks: al id -> {"md", "wc", "src", "at": {field: ms}}. Each field's last choice wins by the
# time it was made, so one sent late does not undo a newer one; null means "back to the automatic match".
PICKS = sphere_pg.KV(DB, "picks", "picks.json")
# When AniList progress was last set to an exact chapter by hand: al id -> {"at": ms} (see mark_read).
PROGRESS_SETS = sphere_pg.KV(DB, "progress_sets", "progress_sets.json")
PICK_FIELDS = {"md": UUID, "wc": ULID, "src": re.compile("md|wc")}


def picks_of(al_id):
    return {k: v for k, v in (PICKS.get(str(al_id)) or {}).items() if k in PICK_FIELDS}


def save_pick(data):
    media_id = valid_media_id(data.get("id"))
    new = {k: data[k] for k in PICK_FIELDS if k in data}
    if not new or any(v is not None and not (isinstance(v, str) and PICK_FIELDS[k].fullmatch(v)) for k, v in new.items()):
        raise Problem(400, "Unknown title")
    for kind in ("md", "wc"):
        if new.get(kind):
            check_pick(kind, media_id, new[kind])
    # `at` 1: chosen before picks were kept here, nobody knows when. Taken only where nothing else is.
    early = data.get("at") == 1
    at = 1 if early else event_time(data.get("at"), data.get("clock"))

    def merge(doc):
        times = doc.setdefault("at", {})
        for k, v in new.items():
            if (k not in times) if early else at >= times.get(k, 0):
                doc[k], times[k] = v, at
        return dict(doc)
    return PICKS.change_one(str(media_id), merge)


def resolve(kind, al_id, titles, pick):
    """{match, candidates, chapters, error} for one source."""
    key = str(al_id)
    stored = (sources.get(key) or {})
    out = {"match": None, "candidates": [], "chapters": [], "error": None}
    try:
        if pick:
            check_pick(kind, al_id, pick)
            match = {"id": pick, "title": "", "picked": True}
        elif stored.get(kind) and time.time() - stored.get(f"{kind}_at", 0) < MATCH_KEEP:
            match = stored[kind]   # a title not found is looked for again next time (with its candidates to pick from)
        else:
            match, out["candidates"] = (md_match if kind == "md" else wc_match)(al_id, titles)
            if match:
                match = {k: match[k] for k in ("id", "title") if k in match} | ({"slug": match["slug"]} if match.get("slug") else {})
            sources.update(key, **{kind: match, f"{kind}_at": int(time.time())})
        out["match"] = match
        if match:
            out["chapters"] = md_chapters(match["id"]) if kind == "md" else wc_chapters(match["id"])
        out["candidates"] = [{k: c.get(k) for k in ("id", "title", "al", "year", "last") if c.get(k) not in (None, "")}
                             for c in out["candidates"]][:12]
    except Problem as e:
        out["error"] = e.text
    except Upstream as e:
        log(f"[{kind}] {al_id}: {e}")
        out["error"] = f"{'MangaDex' if kind == 'md' else 'Weeb Central'} could not be reached."
    return out


# At most this many titles are looked up at the sources at once; more fail fast rather than queue up. Guests (and
# the background warmer) get only part of them, so the owner can always open a title.
lookup_slots = threading.BoundedSemaphore(4)
guest_slots = threading.BoundedSemaphore(2)
SOURCE_ERROR_KEEP = 30   # an answer where a source failed is kept this long, not the full 10 minutes


def chapters(al_id, titles, picks, force=False, guest=False):
    def make():
        if guest and not guest_slots.acquire(blocking=False):
            raise Busy("Busy looking up other titles. Try again in a moment.")
        try:
            if not lookup_slots.acquire(blocking=False):
                raise Busy("Busy looking up other titles. Try again in a moment.")
            try:
                futures = {k: source_pool.submit(resolve, k, al_id, titles, picks.get(k)) for k in ("md", "wc")}
                found = {k: f.result() for k, f in futures.items()}
            finally:
                lookup_slots.release()
        finally:
            if guest:
                guest_slots.release()
        top = {k: max((counted(c) for c in v["chapters"] if c["n"] is not None), default=-1) for k, v in found.items()}
        prefer = "md" if found["md"]["chapters"] and top["md"] >= top["wc"] else "wc" if found["wc"]["chapters"] else "md"
        latest = max(top.values())
        chosen = picks_of(al_id)   # what new chapters are told by: the owner's titles, not a guest's automatic ones
        if latest >= 0 and all(picks.get(k) == chosen.get(k) for k in ("md", "wc")):
            sources.update(str(al_id), latest={"n": label_of(latest), "src": "md" if top["md"] >= top["wc"] else "wc", "at": int(time.time())})
        return {"sources": found, "prefer": prefer}
    return chapter_cache.get(("chapters", al_id, picks.get("md"), picks.get("wc")), 600, make, force,
                             ttl_of=lambda v: SOURCE_ERROR_KEEP if any(s["error"] for s in v["sources"].values()) else 600)


def chapter_of_title(al_id, kind, chapter_id, guest):
    """True when this chapter is in the title's own chapter list (no picks): how a guest's /api/pages is bound to
    titles the site would show, instead of any chapter id at either source."""
    m = info(al_id)
    titles = [t for t in dict.fromkeys([m["romaji"], m["english"], m["title"]]) if t][:3]
    found = chapters(al_id, titles, {}, guest=guest)["sources"].get(kind) or {}
    return any(c["id"] == chapter_id for c in found.get("chapters") or [])


def pages(kind, chapter_id, saver=False, force=False):
    if kind == "md":
        if not UUID.fullmatch(chapter_id):
            raise Problem(400, "Unknown chapter")
        return cache.get(("pages", kind, chapter_id, saver), 540, lambda: md_pages(chapter_id, saver), force)
    if not ULID.fullmatch(chapter_id):
        raise Problem(400, "Unknown chapter")
    return cache.get(("pages", kind, chapter_id), 3000, lambda: wc_pages(chapter_id), force)


# The Reading list's titles are looked up in the background (one at a time, gently), so the home page can say
# which ones have new chapters without anyone opening them first.
warm_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="warm")
warming = set()
WARM_EVERY = 6 * 3600


def warm_later(entries):
    known = latest_of(entries[:40])
    for e in entries[:40]:
        latest = known.get(str(e["id"])) or {}
        if e["id"] in warming or time.time() - latest.get("at", 0) < WARM_EVERY:
            continue
        warming.add(e["id"])
        titles = [t for t in dict.fromkeys([e.get("romaji"), e.get("english"), e.get("title")]) if t][:3]
        warm_pool.submit(_warm, e["id"], titles, e.get("progress") or 0, e.get("title") or "")


def _warm(al_id, titles, progress=0, name=""):
    try:
        chapters(al_id, titles, picks_of(al_id), force=True, guest=True)   # the guests' share: never in the owner's way
        if alerts_on():
            latest = chapter_number(((sources.get(str(al_id)) or {}).get("latest") or {}).get("n"))
            check_alert(al_id, name, progress, latest)
    except Exception as ex:   # a background nicety: never worth more than a log line
        log(f"[warm] {al_id}: {type(ex).__name__}")
    finally:
        warming.discard(al_id)


# ------------------------------------------------- places and history ----
# Where the owner is in each title (the page's own "library" entry: source, chapter, page, chapters finished), kept
# here so a phone and a TV pick up from the same page. Table places: al id -> entry. The newer entry (by its
# `updated`) wins; finished chapters are merged. Finishing a chapter also adds a line to the reading history (table
# history, key "log": {"items": [...]}, oldest first). The owner's only: guests get neither.
# Devices send things late (they were offline), twice and out of order, so everything goes by the time it happened:
# docs/progress.md has the rules.

PLACES = sphere_pg.KV(DB, "places", "places.json")
HISTORY = sphere_pg.KV(DB, "history", "history.json")
PLACE_READ_MAX = 3000
PLACES_SHOWN = 150
HISTORY_MAX = 2000
HISTORY_REPEAT = 6 * 3600   # the same chapter finished again within this long is one line, not two
PLACE_BODY_MAX = 262144


def _text(value, longest):
    return value if isinstance(value, str) and len(value) <= longest and not CONTROL.search(value) else None


def _https(value):
    value = _text(value, 500)
    return value if value and value.startswith("https://") else ""


def _count(value, high=100000):
    return value if isinstance(value, int) and not isinstance(value, bool) and 0 <= value <= high else None


def clean_place(data):
    """The entry the page sent, with only known fields of the right shape (anything else is refused or dropped)."""
    media_id = valid_media_id(data.get("id"))
    src, cid = data.get("src"), data.get("cid")
    if src not in ("md", "wc") or not isinstance(cid, str) or not (UUID if src == "md" else ULID).fullmatch(cid):
        raise Problem(400, "Unknown chapter")
    updated = _count(data.get("updated"), 10**14)
    if not updated:
        raise Problem(400, "Bad request")
    n = data.get("n")
    if isinstance(n, bool) or not (n is None or (isinstance(n, (int, float)) and 0 <= n < 100000)):
        raise Problem(400, "Bad request")
    read = data.get("read") if isinstance(data.get("read"), list) else []
    read = [r for r in read if _text(r, 120)][-PLACE_READ_MAX:]
    out = {"id": media_id, "src": src, "cid": cid, "updated": updated, "n": n, "read": read,
           "ch": _text(data.get("ch"), 120) or "?", "title": _text(data.get("title"), 300) or "",
           "cover": _https(data.get("cover")), "banner": _https(data.get("banner")),
           "p": _count(data.get("p"), 10000) or 1, "total": _count(data.get("total"), 10000) or 0, "done": data.get("done") is True}
    out["updated"] = event_time(updated, data.get("clock"))
    if _text(data.get("dev"), 16):
        out["dev"] = data["dev"]
    if data.get("mode") in ("paged", "strip"):
        out["mode"] = data["mode"]
    return out


def clean_finished(data):
    """The chapters finished since the device last got through ([{mark, ch, n, src, at}]), or None from a page that
    does not send them (one from before 2026-12-25 still open somewhere)."""
    if not isinstance(data.get("finished"), list):
        return None
    out = []
    for f in data["finished"][-500:]:
        if isinstance(f, dict) and _text(f.get("ch"), 120) and _count(f.get("at"), 10**14):
            n = f.get("n")
            out.append({"ch": f["ch"], "mark": _text(f.get("mark"), 120) or f["ch"], "at": event_time(f["at"], data.get("clock")),
                        "n": n if isinstance(n, (int, float)) and not isinstance(n, bool) and 0 <= n < 100000 else None,
                        "src": f.get("src") if f.get("src") in ("md", "wc") else None})
    return out


def _now_ms():
    return int(time.time() * 1000)


def event_time(value, clock=None):
    """When something happened on a device, in this server's time (ms). `clock` is what the device's own clock said as it
    sent this, so only how long ago matters and a wrong clock changes nothing. Never later than now."""
    now = _now_ms()
    at = _count(value, 10**14) or now
    if _count(clock, 10**14):
        at += now - clock
    return max(1, min(at, now))


def cleared_at():
    """When the places were last cleared (ms): older entries a device still holds are dropped there, not sent back."""
    return (PLACES.get("_cleared") or {}).get("updated") or 0


def save_place(data):
    return place_update(data)["place"]


def place_update(data):
    """Merges one entry into the stored one. {"place": the stored entry as it now is, "other": the place another
    device had left there that this one had not heard of (`synced`: the last it saw), or None}."""
    new, finished, cleared, other = clean_place(data), clean_finished(data), cleared_at(), []
    born = event_time(data["born"], data.get("clock")) if _count(data.get("born"), 10**14) else None
    synced = _count(data.get("synced"), 10**14) or 0
    noted = [{"id": new["id"], "title": new["title"], **{k: f[k] for k in ("ch", "n", "src", "at")}} for f in finished or []]

    def merge(doc):
        # `cut`: when this title (or everything) was last removed. What a device marked before that stays removed.
        cut = max(cleared, doc.get("cut") or 0, (doc.get("updated") or 0) if doc.get("dropped") else 0)
        if new["updated"] <= cut:
            return dict(doc)
        if doc.get("dropped"):
            doc.clear()
        marks = new["read"]
        if finished is not None and born is not None and born <= cut:
            marks = [f["mark"] for f in finished if f["at"] > cut]
        read = list(dict.fromkeys([*(doc.get("read") or []), *marks]))[-PLACE_READ_MAX:]
        if finished is None and new["done"] and not (doc.get("done") and doc.get("cid") == new["cid"]):
            noted.append({"id": new["id"], "ch": new["ch"], "n": new["n"], "src": new["src"],
                          "title": new["title"] or doc.get("title") or "", "at": _now_ms()})
        if (new.get("dev") and doc.get("dev") and doc["dev"] != new["dev"] and doc["updated"] > synced
                and (doc["cid"], doc["p"]) != (new["cid"], new["p"])):
            other.append({k: doc.get(k) for k in ("src", "cid", "ch", "p", "total", "done", "updated")})
        if new["updated"] >= (doc.get("updated") or 0):
            doc.clear()
            doc.update(new)
        doc["read"] = read
        if cut:
            doc["cut"] = cut
        return dict(doc)
    stored = PLACES.change_one(str(new["id"]), merge)
    for line in noted:   # history is what was read, whatever became of the place since
        note_history(line, line.pop("at") / 1000)
    return {"place": stored if stored.get("id") else {}, "other": other[0] if other else None}


def drop_place(media_id, at=None, clock=None):
    """Leaves a marker, so a device that still has the entry removes it instead of sending it back. One sent late
    (`at`, ms) spares a place that was read on since."""
    media_id, at = valid_media_id(media_id), event_time(at, clock)

    def drop(doc):
        if (doc.get("updated") or 0) <= at:
            doc.clear()
            doc.update(id=media_id, dropped=True, updated=at)
    PLACES.change_one(str(media_id), drop)


def clear_places(at=None, clock=None):
    at = event_time(at, clock)

    def wipe(data):
        for k in [k for k, v in data.items() if k != "_cleared" and (v.get("updated") or 0) <= at]:
            del data[k]
        data["_cleared"] = {"updated": max(at, (data.get("_cleared") or {}).get("updated") or 0)}
    PLACES.change(wipe)


def all_places():
    """The newest entries (removal markers included), by al id."""
    found = [v for k, v in PLACES.all().items() if not k.startswith("_") and isinstance(v, dict) and v.get("id")]
    found.sort(key=lambda v: -(v.get("updated") or 0))
    return {str(v["id"]): v for v in found[:PLACES_SHOWN]}


def note_history(item, now=None):
    now = int(now or time.time())

    def add(doc):
        items = doc.setdefault("items", [])
        for old in items:
            if old.get("id") == item["id"] and old.get("ch") == item["ch"] and abs(now - old.get("at", 0)) < HISTORY_REPEAT:
                return False
        items.append({**item, "at": now})
        items.sort(key=lambda i: i.get("at", 0))   # one read offline comes in after later ones
        del items[:-HISTORY_MAX]
        return True
    return HISTORY.change_one("log", add)


def history(now=None):
    """The newest 200 lines, and counts over the last week, month and year."""
    now = now or time.time()
    items = (HISTORY.get("log") or {}).get("items") or []
    within = lambda days: [i for i in items if now - i.get("at", 0) < days * 86400]  # noqa: E731
    month = within(30)
    days = {time.strftime("%Y-%m-%d", time.gmtime(i["at"])) for i in month}
    stats = {"week": len(within(7)), "month": len(month), "year": len(within(365)), "total": len(items),
             "titlesMonth": len({i.get("id") for i in month}), "daysMonth": len(days)}
    return {"items": list(reversed(items[-200:])), "stats": stats}


# ------------------------------------------------- new chapter alerts ----
# Off unless a Discord webhook is configured (MANGAVIEWER_ALERT_WEBHOOK, or the file MANGAVIEWER_ALERT_FILE holding the
# URL). When the background lookup of the Reading list finds a chapter past both the owner's AniList progress and
# the last one already announced, one plain message goes to that webhook. The first sighting of a title only records
# where it is (no flood of old news when alerts are turned on). Table alerts: al id -> {"n": last announced}; the row
# lock in change_one makes sure that two pods never announce the same chapter twice. --dry-run logs instead.

ALERTS = sphere_pg.KV(DB, "alerts", "alerts.json")
ALERT_HOOK = re.compile(r"https://(?:discord\.com|discordapp\.com|ptb\.discord\.com|canary\.discord\.com)/api/webhooks/\d{5,30}/[\w-]{20,120}")
ALERT_EVERY = WARM_EVERY // 2   # a title warmed just under WARM_EVERY ago is looked at on the next round


def alert_webhook():
    value = os.environ.get("MANGAVIEWER_ALERT_WEBHOOK") or ""
    if not value and os.environ.get("MANGAVIEWER_ALERT_FILE"):
        try:
            value = Path(os.environ["MANGAVIEWER_ALERT_FILE"]).read_text("utf-8").strip()
        except OSError:
            value = ""
    return value if ALERT_HOOK.fullmatch(value) else ""


def alerts_on():
    return bool(alert_webhook())


def check_alert(al_id, name, progress, latest, send=None):
    """Announces chapter `latest` of this title when it is new to the owner; True when a message went out."""
    if latest is None:
        return False
    latest = int(latest)

    def claim(doc):
        seen = doc.get("n")
        if seen is None:
            doc["n"] = max(latest, progress)   # first sighting: only remember where it is
            return False
        if latest <= max(seen, progress):
            if progress > seen:
                doc["n"] = progress
            return False
        doc["n"] = latest
        return True
    if not ALERTS.change_one(str(al_id), claim):
        return False
    behind = latest - progress
    text = (f"**New chapter**\n{name or f'AniList {al_id}'}: chapter {latest}"
            f" ({behind} unread)\nhttps://{PUBLIC_HOST}/manga/{al_id}?go=next")
    (send or send_alert)(text)
    return True


def send_alert(text):
    hook = alert_webhook()
    if not hook:
        return
    if DRY_RUN:
        log(f"[alert] dry run: would send {text.splitlines()[1]!r}")
        return
    try:
        status, _ = fetch(hook, data={"content": text, "allowed_mentions": {"parse": []}}, timeout=15)
        if status >= 400:
            log(f"[alert] the webhook answered {status}")
    except Upstream as e:
        log(f"[alert] could not send: {e}")


def alert_loop():
    """With alerts on, the Reading list is looked over every few hours even when nobody opens the site."""
    time.sleep(300)
    while True:
        try:
            if alerts_on():
                reading(force=True)   # warm_later() then looks up each title, and _warm() checks it
        except Exception as e:   # noqa: BLE001 - tried again next time
            log(f"[alert] could not look at the Reading list: {type(e).__name__}")
        time.sleep(ALERT_EVERY)


# --------------------------------------------------------- image relay ----

RELAY_HOST = re.compile(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z](?:[a-z0-9-]{0,61}[a-z0-9])?")


def plain_host(host):
    """A plain public-looking DNS name (dots, letters at the end): no IP literal, no single label like localhost."""
    if not RELAY_HOST.fullmatch(host or ""):
        return False
    try:
        ipaddress.ip_address(host)
        return False
    except ValueError:
        return True


def relay_allowed(url):
    try:
        parts = urlsplit(url)
        host = (parts.hostname or "").lower()
        parts.port   # raises ValueError for a port that is not a number
    except ValueError:
        return False
    # A plain DNS name only: no percent-escapes or other characters http.client would read differently.
    if parts.scheme != "https" or parts.username is not None or not plain_host(host):
        return False
    return host.endswith(".mangadex.network") or host == "uploads.mangadex.org" or host in wc_image_hosts


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """An allowed image host may not send the relay on somewhere else (another site, or this PC's own services)."""

    def redirect_request(self, *_args, **_kw):
        return None   # urllib then raises HTTPError for the 3xx


class _PublicHTTPSConnection(http.client.HTTPSConnection):
    """Connects only to a public address of the host (never this PC, the LAN or the cluster), and to the very address
    it checked, so a name that changes its answer between the check and the connection (DNS rebinding) gains nothing.
    The certificate is still checked against the host name."""

    def connect(self):
        found = socket.getaddrinfo(self.host, self.port, type=socket.SOCK_STREAM)
        public = [f[4] for f in found if ipaddress.ip_address(f[4][0].split("%")[0]).is_global]
        if not public:
            raise OSError(f"{self.host} has no public address")
        sock = socket.create_connection(public[0][:2], self.timeout, self.source_address)
        try:
            self.sock = self._context.wrap_socket(sock, server_hostname=self.host)
        except BaseException:
            sock.close()
            raise


class _RelayTLS(_SharedTLS):
    def https_open(self, req):
        return self.do_open(_PublicHTTPSConnection, req, context=self.context())


relay_opener = urllib.request.build_opener(_NoRedirect, _RelayTLS)
# Relayed images at once, and the largest one read whole (one sent without a length); 6 x 8 MB stays far inside the
# pod's memory limit. Images with a length are passed on in pieces and may be up to IMAGE_MAX.
relay_slots = threading.BoundedSemaphore(6)
RELAY_BUFFER_MAX = 8_000_000


# -------------------------------------------------------------- server ----

PAGE_CSS = """:root{color-scheme:dark}*{box-sizing:border-box}
body{margin:0;min-height:100dvh;display:grid;place-items:center;padding:16px;background:#1b1a18;color:#ece8e1;
font:15px/1.5 ui-sans-serif,-apple-system,"Segoe UI",Inter,Roboto,sans-serif;-webkit-font-smoothing:antialiased}
main{width:min(100%,380px);background:#22211e;border:1px solid #3a3834;border-radius:16px;padding:28px 24px;text-align:center}
.logo{width:56px;height:56px;margin:0 auto 14px;display:block}
h1{font-size:20px;margin:0 0 6px;letter-spacing:-.2px}p{margin:0 0 20px;color:#b8b2a8;font-size:14px}
a.btn{display:flex;align-items:center;justify-content:center;gap:10px;padding:12px 16px;border-radius:10px;
background:#ece8e1;color:#1b1a18;font-weight:600;text-decoration:none}a.btn:active{transform:scale(.98)}
a.btn svg{width:20px;height:20px}a.alt{display:inline-block;margin-top:14px;color:#8a847a;font-size:13px}
.bad{color:#e06c6c}"""
LOGO = ('<svg class="logo" viewBox="0 0 512 512" aria-hidden="true"><rect width="512" height="512" rx="112" fill="#2a2926"/>'
        '<path d="M136 150c40-14 80-14 120 8v220c-40-22-80-22-120-8z" fill="#d97757"/>'
        '<path d="M376 150c-40-14-80-14-120 8v220c40-22 80-22 120-8z" fill="#ece8e1"/></svg>')


def message_page(title, text, link="/login", label="Try again", bad=False, alt=None):
    esc = lambda v: str(v).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;")  # noqa: E731
    return (f'<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, '
            f'initial-scale=1"><meta name="robots" content="noindex, nofollow"><meta name="theme-color" content="#1b1a18">'
            f'<title>{esc(title)} · Manga</title><link rel="icon" href="/icon.svg"><style>{PAGE_CSS}</style></head><body><main>{LOGO}'
            f'<h1>{esc(title)}</h1><p class="{"bad" if bad else ""}">{esc(text)}</p>'
            f'<a class="btn" href="{esc(link)}">{esc(label)}</a>'
            + (f'<a class="alt" href="{esc(alt[0])}">{esc(alt[1])}</a>' if alt else "") + '</main></body></html>')


def safe_next(value):
    value = str(value or "")
    if not value.startswith("/") or value.startswith("//") or "\\" in value or len(value) > 500 or CONTROL.search(value):
        return "/"
    return value


LOCATION_SAFE = "/?&=%#:@!$'()*+,;~-._"   # kept as they are in a redirect target; anything else is %-escaped
APP_PATHS = re.compile(r"^/(?:search|browse|library|manga/\d{1,9}(?:/(?:md|wc)/[\w-]{1,40})?)?/?$")

# Text answers (pages, scripts, JSON) go out gzipped to whoever accepts it: the tunnel carries a quarter of the bytes.
GZIP_TYPES = ("text/", "application/json", "application/manifest+json", "image/svg+xml")
GZIP_MIN = 1024   # below this the saving is not worth the header


def gzip_ok(content_type):
    return content_type.startswith(GZIP_TYPES)


def accepts_gzip(headers):
    for part in headers.get("Accept-Encoding", "").lower().split(","):
        name, _, q = part.strip().partition(";")
        if name.strip() in ("gzip", "x-gzip"):
            return q.replace(" ", "") not in ("q=0", "q=0.0", "q=0.00", "q=0.000")
    return False


# Files are kept in memory with an ETag (and gzipped once, when that is smaller), and read again only when
# they change on disk.
_assets, _assets_lock = {}, threading.Lock()


def asset(path):
    """(body, etag, gzipped body or None) of a file, or None when it is missing."""
    found = _assets.get(path)
    if found is None:
        def parse(raw):
            packed = gzip.compress(raw, 9, mtime=0) if len(raw) >= GZIP_MIN else raw
            return raw, '"' + hashlib.blake2b(raw, digest_size=12).hexdigest() + '"', packed if len(packed) < len(raw) else None
        with _assets_lock:
            found = _assets.setdefault(path, WatchedFile(path, parse))
    return found.get()


_csp_memo = {}
INLINE_SCRIPT = re.compile(rb"<script(?![^>]*\bsrc=)[^>]*>(.*?)</script>", re.S | re.I)


def app_csp(raw, etag):
    """APP_CSP with the sha256 of every inline <script> in this version of index.html."""
    # Browsers hash a script as parsed, with CRLF and CR line ends turned into LF: hashing the raw bytes of a CRLF
    # copy (an image built from a Windows checkout) blocks every inline script and leaves a blank page.
    csp = _csp_memo.get(etag)
    if csp is None:
        texts = (s.replace(b"\r\n", b"\n").replace(b"\r", b"\n") for s in INLINE_SCRIPT.findall(raw))
        csp = APP_CSP.format(hashes=" ".join(f"'sha256-{base64.b64encode(hashlib.sha256(s).digest()).decode()}'" for s in texts))
        _csp_memo.clear()   # one version of the page at a time
        _csp_memo[etag] = csp
    return csp


# ---- the page's own health ----
# A page whose scripts the browser refuses still answers 200, so /healthz alone said nothing when a CSP mismatch left
# the page blank (2026-12-10). The CSP asks browsers to report what it blocks (report-uri, with a sample of the
# script); a report counts only when the sample is the start of one of this page's own inline scripts (not an
# extension's) under the policy served now. It is kept in the database, so every pod's /healthz says ok: false until
# a deploy changes the policy, and the monitor shows the site as degraded.
PAGE_REPORTS = sphere_pg.KV(DB, "page_reports")
PAGE_REPORT_DAYS = 2
_page_seen = {"at": 0.0, "value": None, "wrote": 0.0}


def _squash(text):
    return " ".join(str(text).split())


def page_policy():
    found = asset(WEB / "index.html")
    return (found[0], app_csp(found[0], found[1])) if found else (b"", "")


def own_script_blocked(report):
    """What to keep from a CSP report that says one of this page's own inline scripts was blocked, else None."""
    if not isinstance(report, dict):
        return None
    directive = str(report.get("effective-directive") or report.get("violated-directive") or "")
    sample = _squash(report.get("script-sample") or "")
    if str(report.get("blocked-uri") or "") != "inline" or not directive.startswith("script-src") or len(sample) < 8:
        return None
    raw, policy = page_policy()
    if not policy or _squash(report.get("original-policy") or "") != _squash(policy):
        return None   # an old copy of the page in some tab, or not our policy at all
    texts = (_squash(s.replace(b"\r\n", b"\n").replace(b"\r", b"\n").decode("utf-8", "replace"))[:400]
             for s in INLINE_SCRIPT.findall(raw))
    if not any(t.startswith(sample) for t in texts):
        return None
    page = urlsplit(str(report.get("document-uri") or "")).path[:200]
    return {"at": int(time.time() * 1000), "policy": hashlib.sha256(policy.encode()).hexdigest(), "page": page,
            "sample": sample[:40]}


def note_page_report(data):
    found = own_script_blocked(data.get("csp-report") if isinstance(data, dict) else None)
    if not found or time.monotonic() - _page_seen["wrote"] < 60:
        return
    _page_seen["wrote"] = time.monotonic()
    log(f"[page] a browser blocked this page's own script ({found['page'] or '/'}: {found['sample']!r})")
    try:
        PAGE_REPORTS.put("blocked", found)
        _page_seen["at"] = 0.0
    except Exception as e:   # noqa: BLE001 - the log line above still says it
        log(f"[page] could not keep the report: {type(e).__name__}")


def page_problem():
    """The /healthz problem while browsers report this page's own script blocked under the policy served now."""
    if time.monotonic() - _page_seen["at"] > 15:
        try:
            _page_seen["value"] = PAGE_REPORTS.get("blocked")
        except Exception:   # noqa: BLE001 - the database's own state is reported separately
            pass
        _page_seen["at"] = time.monotonic()
    found = _page_seen["value"]
    if not isinstance(found, dict) or time.time() * 1000 - found.get("at", 0) > PAGE_REPORT_DAYS * 86_400_000:
        return None
    if found.get("policy") != hashlib.sha256(page_policy()[1].encode()).hexdigest():
        return None   # a later deploy changed the page or its policy
    return f"browsers block the page's script ({found.get('page') or '/'}), so it does not load"


class Server(ThreadingHTTPServer):
    daemon_threads = True
    # On Windows SO_REUSEADDR lets a second copy bind the same port; take it exclusively instead.
    allow_reuse_address = os.name != "nt"

    def server_bind(self):
        if os.name == "nt":
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()

    def handle_error(self, request, client_address):
        if isinstance(sys.exc_info()[1], (ConnectionError, TimeoutError)):
            return
        ERRORS.report(sys.exc_info()[1])
        super().handle_error(request, client_address)


# Headers that only a request through the tunnel carries (Cloudflare's, and the gateway's X-Forwarded-*).
LOCAL_NEVER = ("Cf-Connecting-IP", "Cf-Ray", "Cf-Visitor", "X-Forwarded-For", "X-Forwarded-Host", "X-Sphere-Auth")
# A program on this PC that changes something over loopback (POST) also sends this header with the token in
# <data>\local-token.txt (made once, readable only by this account), as music does with X-Music-Token.
LOCAL_TOKEN_HEADER = "X-Manga-Token"
# In the cluster the same token comes from the secret manga-local-token (MANGAVIEWER_LOCAL_TOKEN_FILE), for
# programs that reach the pod through `sk port-forward` (which arrives on the pod's loopback).
LOCAL_TOKEN_FILE = Path(os.environ.get("MANGAVIEWER_LOCAL_TOKEN_FILE") or STATE / "local-token.txt")


def owner_only(path):
    """Only this account may read the file: no inherited access (other accounts on this PC, sandbox users)."""
    if os.name == "nt":
        if not os.environ.get("USERNAME"):
            raise RuntimeError(f"cannot restrict {path.name}: USERNAME is not set")
        done = subprocess.run(["icacls", str(path), "/inheritance:r", "/grant:r", f"{os.environ['USERNAME']}:F"],
                              capture_output=True, check=False, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        if done.returncode != 0:   # never write the secret into a file others may still read
            raise RuntimeError(f"cannot restrict {path.name}: icacls exited {done.returncode}")
    else:
        os.chmod(path, 0o600)


def local_token():
    try:
        s = LOCAL_TOKEN_FILE.read_text("ascii").strip()
        if len(s) >= 32 and all(c in "0123456789abcdef" for c in s):
            return s
    except (OSError, ValueError):
        pass
    s = secrets.token_hex(32)
    LOCAL_TOKEN_FILE.write_bytes(b"")   # restrict it before the secret goes in
    owner_only(LOCAL_TOKEN_FILE)
    LOCAL_TOKEN_FILE.write_text(s, "ascii")
    return s


LOCAL_TOKEN = local_token()


def digits(value, longest=9):
    """Plain ASCII digits only (str.isdigit also says yes to '²' and other digits int() refuses)."""
    return value.isascii() and value.isdigit() and len(value) <= longest


def int_arg(value, low, high, default):
    return int(value) if digits(value) and low <= int(value) <= high else default


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "MangaViewer"
    sys_version = ""
    timeout = 120

    def log_message(self, *_):
        pass

    # ---- answering ----
    def send(self, status, body=b"", content_type="text/plain; charset=utf-8", extra=None, packed=None):
        """`packed`: the body already gzipped (a file's, made once); other text is gzipped here as it goes out."""
        if isinstance(body, str):
            body = body.encode()
        headers = {**HEADERS, "Content-Type": content_type, "Cache-Control": "no-store", **(extra or {})}
        if status == 200 and len(body) >= GZIP_MIN and gzip_ok(content_type):
            headers["Vary"] = "Accept-Encoding"
            if accepts_gzip(self.headers):
                body = packed if packed is not None else gzip.compress(body, 5, mtime=0)
                headers["Content-Encoding"] = "gzip"
        headers["Content-Length"] = str(len(body))
        self.send_response(status)
        if status == 304:
            del headers["Content-Type"], headers["Content-Length"]
        for key, value in headers.items():
            for one in value if isinstance(value, list) else [value]:
                self.send_header(key, one)
        self.end_headers()
        if body and self.command != "HEAD":
            self.wfile.write(body)

    def json(self, status, data, extra=None):
        self.send(status, json.dumps(data, separators=(",", ":")), "application/json", extra)

    def file(self, path, content_type, cache="private, max-age=86400", csp=None):
        found = asset(path)
        if not found:
            return self.send(404, "Not found")
        body, etag, packed = found
        if packed is None or not gzip_ok(content_type):
            packed = None
        elif accepts_gzip(self.headers):
            etag = etag[:-1] + '-gz"'   # the gzipped copy is a different answer, so it gets its own strong ETag
        extra = {"Cache-Control": cache, "ETag": etag}
        if packed is not None:
            extra["Vary"] = "Accept-Encoding"
        if content_type.startswith("text/html"):
            extra["Content-Security-Policy"] = app_csp(body, found[1])
        elif csp:
            extra["Content-Security-Policy"] = csp
        if etag in self.headers.get("If-None-Match", ""):
            return self.send(304, b"", content_type, extra)
        return self.send(200, body, content_type, extra, packed)

    # ---- who is asking ----
    def local(self):
        """Made on this PC itself, not through the tunnel. The gateway connects from loopback too, so what tells
        them apart is the Host (the gateway always sends the public name) and the headers it and Cloudflare add."""
        try:
            loopback = ipaddress.ip_address(self.client_address[0]).is_loopback
        except ValueError:
            loopback = False
        host = self.headers.get("Host", "").lower()
        return (loopback and host in self.server.local_hosts
                and not any(self.headers.get(h) for h in LOCAL_NEVER) and self.not_another_site(host))

    def not_another_site(self, host):
        """Not a page on another site making the owner's browser ask (anime's rule): a browser names the page in
        Origin and says in Sec-Fetch-Site whether it is this site's own. A plain program sends neither."""
        origin = self.headers.get("Origin")
        if origin is not None and origin.lower() != f"http://{host}":
            return False
        site = self.headers.get("Sec-Fetch-Site")
        return site is None or site in ("same-origin", "none")

    def local_token_ok(self):
        got = self.headers.get(LOCAL_TOKEN_HEADER) or ""
        return secrets.compare_digest(got.encode("ascii", "replace"), LOCAL_TOKEN.encode())

    def who(self):
        """The signed-in account; a request made on this PC itself (not through the tunnel) needs none. Without the
        X-Manga-Token header such a request is treated like a guest link: it can browse and read, but sees no
        AniList account (another account on this PC, or a sandboxed program, must not read the owner's lists)."""
        if self.local():
            return {"login": "this PC", "local": True, "guest": not self.local_token_ok()}
        return self.server.gate.sphere(self.headers.get("X-Sphere-Auth"), self.server.hostname)

    def bad_framing(self):
        """A body this server would not read (any on GET/HEAD, chunked anywhere, or two lengths) would otherwise
        be taken for the next request on the connection: refuse it and hang up."""
        lengths = self.headers.get_all("Content-Length") or []
        if self.headers.get("Transfer-Encoding") is not None or len(lengths) > 1:
            return True
        return self.command != "POST" and bool(lengths) and lengths[0].strip() != "0"

    # ---- routes ----
    def do_GET(self):
        self.route()

    do_HEAD = do_GET
    do_POST = do_GET

    def route(self):
        self.body_read = False
        if self.bad_framing():
            self.close_connection = True
            return self.send(400, "Bad request", extra={"Connection": "close"})
        try:
            self.handle_route()
        except Problem as e:
            self.json(e.status, {"error": e.text})
        except (BrokenPipeError, ConnectionError):
            self.close_connection = True
        except Upstream as e:
            log(f"[upstream] {self.path.split('?')[0]}: {e}")
            try:
                self.json(502, {"error": "A source could not be reached. Try again in a moment."})
            except Exception:
                self.close_connection = True
        except Exception as e:
            log(f"[error] {self.path.split('?')[0]}: {type(e).__name__}: {str(e)[:200]}")
            path = self.path.split("?")[0]
            ERRORS.report(e, self.command, path if path in ERROR_ROUTES else "/other", self.headers.get("traceparent"))
            try:
                self.json(500, {"error": "Something went wrong. Try again."})
            except Exception:
                self.close_connection = True
        finally:
            if self.command == "POST" and not self.body_read:   # its body is still on the connection
                self.close_connection = True

    def body(self, limit=4096):
        given = (self.headers.get("Content-Length") or "0").strip()
        length = int(given) if digits(given, 6) else -1   # int() would also take "+5", " 5" or "1_0"
        if not 0 <= length <= limit:
            self.close_connection = True
            raise Problem(400, "Bad request")
        raw = self.rfile.read(length)
        self.body_read = len(raw) == length
        try:
            data = json.loads(raw or b"{}")
        except ValueError:
            raise Problem(400, "Bad request") from None
        return data if isinstance(data, dict) else {}

    def handle_route(self):
        server = self.server
        host = self.headers.get("Host", "").lower()
        if host not in server.hosts:
            self.close_connection = True
            return self.json(403, {"error": "forbidden"})
        url = urlsplit(self.path)
        path, query, method = url.path, parse_qs(url.query), self.command
        one = lambda name: (query.get(name) or [""])[0].strip()  # noqa: E731
        if path == "/csp-report" and method == "POST":
            data = self.body() if self.who() else {}
            note_page_report(data)
            return self.send(204, b"")
        if method == "POST":
            origin = self.headers.get("Origin")
            if origin is not None and urlsplit(origin).netloc.lower() != host:
                self.close_connection = True
                return self.json(403, {"error": "forbidden"})
        elif path == "/livez":   # the process answers (the cluster's liveness probe): never the database's state
            return self.json(200, health(True))
        elif path == "/healthz":
            ok = DB.health()
            if not ok:
                return self.json(503, health(False, error="database unavailable", build=build_info(ROOT)))
            problem = page_problem()   # still 200: the pods can serve, the page itself is broken
            return self.json(200, health(not problem, **({"problems": [problem]} if problem else {}),
                                         build=build_info(ROOT)))
        user = self.who()
        html = lambda text, status=200, extra=None: self.send(status, text, "text/html; charset=utf-8", extra)  # noqa: E731

        # ---- signing in (at the gateway) ----
        if path == "/login" and method != "POST":
            if user:   # percent-encoded: a header can carry only Latin-1, and non-ASCII is sent as UTF-8 escapes
                return self.send(303, extra={"Location": quote(safe_next(one("next")), safe=LOCATION_SAFE)})
            return html(message_page("Manga", "Sign in with spherein.space to read and keep your AniList up to date.",
                                     "/.sphere/login", "Sign in with spherein.space"), 401)
        if path in OPEN and method != "POST":
            return self.file(*OPEN[path], *(("no-cache",) if path in REVALIDATE else ()))
        if not user:
            if method == "POST":
                self.body()
            if method != "POST" and "text/html" in self.headers.get("Accept", ""):
                return self.send(303, extra={"Location": "/login?" + urlencode({"next": safe_next(self.path)})})
            return self.json(401, {"error": "Sign in first", "login": "/login"})

        if method == "POST":
            data = self.body(PLACE_BODY_MAX if path == "/api/place" else 4096)
            if user.get("local") and not self.local_token_ok():
                raise Problem(403, f"A change made on this PC needs the {LOCAL_TOKEN_HEADER} header (the token is in local-token.txt in the data folder).")
            # Every change here is the owner's: a guest link (or this PC without the token) changes nothing.
            if path in ("/api/read", "/api/progress", "/api/score") and user.get("guest"):
                raise Problem(403, "A guest link cannot change AniList.")
            if path in ("/api/place", "/api/places/clear", "/api/pick") and user.get("guest"):
                raise Problem(403, "A guest link keeps its place on its own device only.")
            if path == "/api/read":
                return self.json(200, mark_read(valid_media_id(data.get("id")), data.get("ch"),
                                                event_time(data["at"], data.get("clock")) if data.get("at") else None))
            if path == "/api/progress":
                return self.json(200, set_progress(valid_media_id(data.get("id")), data.get("ch"), data.get("status")))
            if path == "/api/score":
                return self.json(200, set_score(valid_media_id(data.get("id")), data.get("score")))
            if path == "/api/place":
                if data.get("drop") is True:
                    drop_place(data.get("id"), data.get("at"), data.get("clock"))
                    return self.json(200, {"dropped": True, "now": _now_ms()})
                return self.json(200, {**place_update(data), "now": _now_ms()})
            if path == "/api/pick":
                return self.json(200, {"pick": save_pick(data)})
            if path == "/api/places/clear":
                clear_places(data.get("at"), data.get("clock"))
                return self.json(200, {"cleared": True})
            return self.json(404, {"error": "Not found"})

        # ---- the app ----
        if APP_PATHS.match(path):
            return self.file(WEB / "index.html", "text/html; charset=utf-8", "private, no-cache")
        if path == "/sw.js":
            return self.file(SW_FILE, "text/javascript; charset=utf-8", "no-cache", SW_CSP)
        if path == "/img":
            return self.relay(one("u"))
        if path == "/api/places":
            if user.get("guest"):
                return self.json(200, {"places": {}, "cleared": 0, "picks": {}, "now": _now_ms()})
            return self.json(200, {"places": all_places(), "cleared": cleared_at(), "picks": PICKS.all(), "now": _now_ms()})
        if path == "/api/history":
            if user.get("guest"):
                return self.json(200, {"items": [], "stats": None})
            return self.json(200, history())
        if path == "/api/me":
            return self.json(200, {"local": bool(user.get("local")), "guest": bool(user.get("guest")), "dry": DRY_RUN})
        if path == "/api/reading":
            if user.get("guest"):   # the owner's AniList stays private: shown as not connected
                return self.json(200, {"connected": False, "entries": []})
            return self.json(200, reading(one("refresh") == "1"))
        if path == "/api/lists":
            if user.get("guest"):
                return self.json(200, {"connected": False, "lists": {s: [] for s in LIST_STATUSES}})
            return self.json(200, all_lists(one("refresh") == "1"))
        if path == "/api/find":
            q = one("q")[:100]
            if len(q) < 2 or CONTROL.search(q):
                return self.json(200, {"results": []})
            return self.json(200, {"results": find(q)})
        if path == "/api/browse":
            sort, country = one("sort") or "trending", one("country").upper()
            if sort not in BROWSE_SORT or country not in ("", "JP", "KR", "CN"):
                raise Problem(400, "Unknown list")
            return self.json(200, browse(sort, country, int_arg(one("page"), 1, 50, 1)))
        if path == "/api/updates":
            return self.json(200, {"items": md_updates()})
        if path == "/api/info":
            if not digits(one("id")):
                raise Problem(400, "Unknown title")
            return self.json(200, info(int(one("id"))))
        if path == "/api/chapters":
            if not digits(one("id")):
                raise Problem(400, "Unknown title")
            guest = bool(user.get("guest"))
            # Choosing a source title by hand is the owner's: a guest gets the automatic matches only.
            picks = {"md": one("md") if UUID.fullmatch(one("md")) else None, "wc": one("wc") if ULID.fullmatch(one("wc")) else None}
            if guest:
                picks = {"md": None, "wc": None}
            else:   # the stored choice first: a device that has not heard of it yet asks without it
                picks.update({k: v for k, v in picks_of(int(one("id"))).items() if k in picks})
            # Always a real, non-adult AniList title (info() refuses others), picked or not. The titles come from
            # AniList, never the request: a made-up title could otherwise store a wrong match for 14 days.
            m = info(int(one("id")))
            titles = [t for t in dict.fromkeys([m["romaji"], m["english"], m["title"]]) if t][:3]
            # A guest reads what is cached (or looks it up once); only the owner can make it look again.
            found = chapters(int(one("id")), titles, picks, one("refresh") == "1" and not guest, guest=guest)
            return self.json(200, {**found, "canPick": not guest, **({} if guest else {"picks": PICKS.get(one("id")) or {}})})
        if path == "/api/pages":
            kind, cid = one("src"), one("cid")
            if kind not in ("md", "wc"):
                raise Problem(400, "Unknown source")
            if user.get("guest"):
                # A guest reads chapters of titles the site shows, not any chapter id at either source.
                if not digits(one("id")) or not (UUID if kind == "md" else ULID).fullmatch(cid) \
                        or not chapter_of_title(int(one("id")), kind, cid, guest=True):
                    raise Problem(404, "Unknown chapter")
            return self.json(200, pages(kind, cid, one("saver") == "1", one("refresh") == "1" and not user.get("guest")))
        return self.json(404, {"error": "Not found"})

    def relay(self, target):
        """One page image, for a browser that could not get it from the source directly."""
        if not relay_allowed(target):
            return self.send(404, "Not found")
        if not relay_slots.acquire(timeout=10):
            return self.send(503, "Busy", extra={"Retry-After": "5"})
        try:
            return self._relay(target)
        finally:
            relay_slots.release()

    def _relay(self, target):
        headers = {"User-Agent": BROWSER_UA, "Accept": "image/avif,image/webp,image/*,*/*"}
        if urlsplit(target).hostname in wc_image_hosts:
            headers["Referer"] = WEEB + "/"
        try:
            with relay_opener.open(urllib.request.Request(target, headers=headers), timeout=30) as r:
                # Raster images only: an SVG (or anything else) could run script under this site's name.
                kind = r.headers.get("Content-Type", "").split(";")[0].strip().lower()
                if kind not in IMAGE_TYPES:
                    return self.send(502, "Not an image")
                # A page image never changes at its address, so a browser that has it need not ask again.
                extra = {"Cache-Control": "private, max-age=604800, immutable", "Content-Security-Policy": IMG_CSP}
                size = (r.headers.get("Content-Length") or "").strip()
                if r.status == 200 and digits(size) and 0 < int(size) <= IMAGE_MAX and not r.headers.get("Content-Encoding"):
                    return self.relay_stream(r, int(size), kind, extra)
                data = r.read(RELAY_BUFFER_MAX + 1)   # no length given: read whole (counted before it is sent)
                if len(data) > RELAY_BUFFER_MAX:
                    return self.send(502, "Image too large")
        except (urllib.error.URLError, OSError, ValueError, http.client.HTTPException):
            return self.send(502, "Image unavailable")
        return self.send(200, data, kind, extra)

    def relay_stream(self, r, size, kind, extra):
        """Passes an image of known size on as it arrives, 64 KB at a time, instead of holding all of it."""
        self.send_response(200)
        for key, value in {**HEADERS, "Content-Type": kind, "Content-Length": str(size), **extra}.items():
            self.send_header(key, value)
        self.end_headers()
        if self.command == "HEAD":
            return None
        left = size
        try:
            while left > 0:
                chunk = r.read(min(65536, left))
                if not chunk:
                    break
                self.wfile.write(chunk)
                left -= len(chunk)
        except (OSError, http.client.HTTPException):
            pass
        if left:   # the source or the reader went away part way: the headers are out, so all that is left is to hang up
            self.close_connection = True
        return None


def watch_for_stalls():
    """Writes every thread's stack to the log while the whole process is frozen (10 s; often from 5 s)."""
    import faulthandler
    try:
        sys.stderr.fileno()
    except (AttributeError, OSError, ValueError):
        return
    # server.log moved aside: point the dump at the new file at once, not up to 5 s later (the old descriptor
    # number may by then belong to something else).
    _RotatingLog.on_reopen = lambda: faulthandler.dump_traceback_later(10, file=sys.stderr)
    while True:
        # re-armed every 5 s (it was every 1 s); the 10 s timeout stays above that, so a
        # normal loop never fires it and any freeze of 10 s or more (often from 5 s) is dumped
        faulthandler.dump_traceback_later(10, file=sys.stderr)
        time.sleep(5)


def main():
    global DRY_RUN
    parser = argparse.ArgumentParser(description="A manga tracker and reader for a phone browser.")
    parser.add_argument("--port", type=int, default=int(os.environ.get("MANGAVIEWER_PORT") or 8799))
    parser.add_argument("--hostname", default=os.environ.get("MANGAVIEWER_HOSTNAME") or "manga.spherein.space",
                        help="the public name the Cloudflare Tunnel serves this under")
    parser.add_argument("--dry-run", action="store_true", default=os.environ.get("MANGAVIEWER_DRY_RUN") == "1",
                        help="log AniList progress changes instead of sending them")
    parser.add_argument("--bind", default=os.environ.get("MANGAVIEWER_BIND") or "127.0.0.1",
                        help="address to listen on (0.0.0.0 in the cluster)")
    parser.add_argument("--import-legacy", metavar="DIR",
                        help="import sources.json from DIR into PostgreSQL (idempotent), then exit")
    parser.add_argument("--catalogue", action="store_true",
                        help="read the search catalogue from MangaDex and make its vectors, then exit (resumes)")
    args = parser.parse_args()
    if args.catalogue:
        build_catalogue()
        return
    if args.import_legacy:
        print(json.dumps(sphere_pg.import_legacy(DB, {"sources.json": sources}, args.import_legacy, log)))
        return
    global PUBLIC_HOST
    DRY_RUN = args.dry_run
    server = Server((args.bind, args.port), Handler)
    server.hostname = args.hostname.strip().lower().strip(".")
    server.local_hosts = {f"127.0.0.1:{args.port}", f"localhost:{args.port}"}
    server.hosts = {server.hostname} | server.local_hosts
    server.gate = Gate()
    PUBLIC_HOST = server.hostname
    ERRORS.install().start()
    threading.Thread(target=watch_for_stalls, name="stall-watch", daemon=True).start()
    threading.Thread(target=alert_loop, name="alerts", daemon=True).start()
    if alerts_on():
        log("[alert] new chapter alerts are on")
    log(f"MangaViewer on http://{args.bind}:{args.port} for https://{server.hostname}{' (dry run: AniList is not changed)' if DRY_RUN else ''}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
