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

It listens on loopback only. A Cloudflare Tunnel rule would put it on
https://<hostname>; there everything but the sign-in page needs a session, from
"Continue with GitHub" (%LOCALAPPDATA%\\MangaViewer\\github.json: client_id,
client_secret, allowed_ids; with no allowed_ids, NewsMap's ADMIN_GITHUB_IDS), or
the sphere-auth gateway's X-Sphere-Auth header. Requests made on this PC itself,
not through the tunnel, need no sign-in.

Python 3.10+, standard library only:  python server.py [--port 8799] [--dry-run]
"""
import argparse
import base64
import gzip
import hashlib
import hmac
import http.client
import ipaddress
import json
import os
import re
import secrets
import socket
import ssl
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
if not (_console(sys.stdout) and _console(sys.stderr)):
    sys.stdout = sys.stderr = _RotatingLog(STATE / "server.log")

sys.path.insert(0, str(ROOT))
from sphere_auth import identity as sphere_identity  # noqa: E402

WEB = ROOT / "web"
OPEN = {   # served without a session
    "/manifest.json": (WEB / "manifest.json", "application/manifest+json"),
    "/icon.svg": (WEB / "icon.svg", "image/svg+xml"),
    "/tv.js": (WEB / "tv.js", "text/javascript"),
}
COOKIE_DAYS = 365
SESSION_COOKIE, STATE_COOKIE = "__Host-manga", "__Host-manga_oauth"
MAX_SESSIONS = 30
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
APP_CSP = ("default-src 'self'; script-src 'self' {hashes}; style-src 'self' 'unsafe-inline'; img-src 'self' https: data: blob:; "
           "connect-src 'self'; object-src 'none'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'")
# A relayed page image: never a document that can run anything, even if opened on its own.
IMG_CSP = "default-src 'none'; style-src 'unsafe-inline'; sandbox"
IMAGE_TYPES = {"image/jpeg", "image/png", "image/webp", "image/gif", "image/avif"}
IMAGE_MAX = 20_000_000
DRY_RUN = False   # --dry-run: AniList changes are logged, not sent


def log(*parts):
    print(time.strftime("%Y-%m-%d %H:%M:%S"), *parts, flush=True)


class Problem(Exception):
    def __init__(self, status, text):
        super().__init__(text)
        self.status, self.text = status, text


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

    def https_open(self, req):
        if _SharedTLS.shared is None:
            context = ssl.create_default_context()
            context.set_alpn_protocols(["http/1.1"])
            _SharedTLS.shared = context
        return self.do_open(http.client.HTTPSConnection, req, context=_SharedTLS.shared)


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
    """At most `per_second` requests to one site, spread out (MangaDex allows ~5/s per IP)."""

    def __init__(self, per_second):
        self.gap, self.lock, self.next = 1 / per_second, threading.Lock(), 0.0

    def wait(self):
        with self.lock:
            now = time.monotonic()
            at = max(now, self.next)
            self.next = at + self.gap
        if at > now:
            time.sleep(at - now)


class TTLCache:
    """key -> value for a while. Requests for the same missing key at the same time wait for one answer."""

    def __init__(self, size=1000):
        self.size, self.data, self.lock, self.pending, self.swept = size, {}, threading.Lock(), {}, 0.0

    def get(self, key, seconds, make, force=False):
        if not force and (hit := self.fresh(key, seconds)):
            return hit[1]
        with self.lock:
            gate = self.pending.setdefault(key, threading.Lock())
        try:
            with gate:
                if not force and (hit := self.fresh(key, seconds)):
                    return hit[1]
                value = make()
                self.put(key, value, seconds)
                return value
        finally:
            with self.lock:
                if self.pending.get(key) is gate:
                    del self.pending[key]

    def fresh(self, key, seconds):
        hit = self.data.get(key)
        return hit if hit and time.time() - hit[0] < seconds else None

    def put(self, key, value, seconds=3600):
        with self.lock:
            now = time.time()
            if now - self.swept > 60:   # entries past their own lifetime are never served again: they go
                self.swept = now
                for k in [k for k, v in self.data.items() if now - v[0] > v[2]]:
                    del self.data[k]
            if len(self.data) >= self.size:   # the older half goes
                for k in sorted(self.data, key=lambda k: self.data[k][0])[: self.size // 2]:
                    del self.data[k]
            self.data[key] = (time.time(), value, seconds)

    def drop(self, *keys):
        for k in keys:
            self.data.pop(k, None)


cache = TTLCache()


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
                    log(f"[files] cannot read {self.path.name}: {type(e).__name__}")
                    self.value = self.default
                self.stamp = (st.st_mtime_ns, st.st_size)
            return self.value


class JsonStore:
    """A small dict kept in a JSON file in the data folder."""

    def __init__(self, name):
        self.file, self.lock = STATE / name, threading.Lock()
        self.data = load_json_dict(self.file)

    def get(self, key, default=None):
        return self.data.get(key, default)

    def update(self, key, **values):
        with self.lock:
            entry = dict(self.data.get(key) or {})
            entry.update(values)
            self.data[key] = entry
            try:
                save_json(self.file, self.data)
            except OSError as e:
                log(f"[files] cannot save {self.file.name}: {type(e).__name__}")
            return entry


def load_json_dict(file):
    """The dict saved in `file`, or {} when there is none. A file that does not parse is kept aside
    (<name>.bad-<time>) and logged, so starting empty never overwrites what was in it."""
    try:
        raw = file.read_bytes()
    except FileNotFoundError:
        return {}
    except OSError as e:
        log(f"[files] cannot read {file.name}: {type(e).__name__}; starting empty")
        return {}
    try:
        data = json.loads(raw.decode("utf-8-sig"))
        if isinstance(data, dict):
            return data
        problem = "not a JSON object"
    except ValueError:
        problem = "not valid JSON"
    bad = file.with_name(f"{file.name}.bad-{time.strftime('%Y%m%d-%H%M%S')}")
    try:
        file.replace(bad)
        log(f"[files] {file.name} was {problem}: kept as {bad.name}, starting empty")
    except OSError as e:
        log(f"[files] {file.name} was {problem} and could not be kept aside ({type(e).__name__}); starting empty")
    return {}


def save_json(file, data):
    """Written whole to a temp file, flushed to disk, then swapped in."""
    tmp = file.with_suffix(".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(json.dumps(data, separators=(",", ":")))
        f.flush()
        os.fsync(f.fileno())
    tmp.replace(file)


# ------------------------------------------------------------- sign-in ----
# "Continue with GitHub": a GitHub app (client id and secret in github.json in
# the data folder) and the GitHub account ids allowed in. The GitHub token is
# used once, to ask who signed in, and never kept.

AUTHORIZE = "https://github.com/login/oauth/authorize"
TOKEN = "https://github.com/login/oauth/access_token"
NEWSMAP_ENV = Path(os.environ.get("NEWSMAP_DIR") or Path.home() / "Desktop" / "NewsMap") / ".env"


def _hash(text):
    return hashlib.sha256(text.encode()).hexdigest()


def parse_env(raw):
    found = {}
    for line in raw.decode("utf-8", "replace").splitlines():
        name, sep, value = line.strip().partition("=")
        if sep and not name.startswith("#"):
            found[name.strip()] = value.strip().strip('"').strip("'")
    return found


def parse_object(raw):
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError("not an object")
    return data


newsmap_env = WatchedFile(NEWSMAP_ENV, parse_env, {})


class Gate:
    def __init__(self):
        self.file = STATE / "sessions.json"
        self.github = WatchedFile(STATE / "github.json", parse_object, {})
        self.lock = threading.Lock()
        self.states = {}   # OAuth state -> (expires, where to go after)
        self._cfg, self._cfg_from = None, None
        saved = load_json_dict(self.file)
        self.sessions = {k: v for k, v in saved.items() if isinstance(v, dict) and v.get("exp", 0) > time.time()}

    def config(self):
        """github.json (and NewsMap's .env), re-read when they change, so editing them needs no restart."""
        raw, env = self.github.get(), newsmap_env.get()
        if self._cfg_from is None or self._cfg_from[0] is not raw or self._cfg_from[1] is not env:
            cfg = dict(raw)
            ids = cfg.get("allowed_ids")
            if not ids:   # the same people as NewsMap, when github.json names nobody
                ids = env.get("ADMIN_GITHUB_IDS", "").replace(" ", "").split(",")
            cfg["allowed_ids"] = frozenset(str(i) for i in ids if str(i).isdigit())
            self._cfg, self._cfg_from = cfg, (raw, env)
        return self._cfg

    def ready(self):
        cfg = self.config()
        return bool(cfg.get("client_id") and cfg.get("client_secret") and cfg["allowed_ids"])

    def begin(self, next_path, redirect_uri):
        cfg, state = self.config(), secrets.token_urlsafe(24)
        now = time.time()
        with self.lock:
            self.states = {k: v for k, v in self.states.items() if v[0] > now}
            if len(self.states) > 200:
                self.states.clear()
            self.states[state] = (now + 600, next_path)
        query = urlencode({"client_id": cfg["client_id"], "redirect_uri": redirect_uri, "state": state, "allow_signup": "false"})
        return state, f"{AUTHORIZE}?{query}"

    def finish(self, state, cookie_state, code, redirect_uri):
        """(session token, where to go) for a good callback, else raises Problem."""
        with self.lock:
            entry = self.states.pop(state, None) if state else None
        if not entry or entry[0] < time.time() or not cookie_state or not hmac.compare_digest(state, cookie_state) or not code:
            raise Problem(400, "This sign-in did not start in this browser, or took too long. Start again.")
        cfg = self.config()
        token = fetch_json(TOKEN, form={"client_id": cfg["client_id"], "client_secret": cfg["client_secret"],
                                        "code": code, "redirect_uri": redirect_uri}).get("access_token")
        if not token:
            raise Problem(502, "GitHub did not finish the sign-in. Start again.")
        user = fetch_json("https://api.github.com/user", headers={"Authorization": f"Bearer {token}",
                                                                  "Accept": "application/vnd.github+json"})
        gid, login = str(user.get("id") or ""), str(user.get("login") or "")
        if not gid.isdigit() or gid not in cfg["allowed_ids"]:
            log(f"[sign-in] GitHub account {login} ({gid}) is not allowed")
            raise Problem(403, f"The GitHub account {login or 'you used'} is not allowed here.")
        session = secrets.token_urlsafe(32)
        with self.lock:
            live = sorted(((k, v) for k, v in self.sessions.items() if v["exp"] > time.time()), key=lambda kv: kv[1]["exp"])
            self.sessions = dict(live[-(MAX_SESSIONS - 1):])
            self.sessions[_hash(session)] = {"exp": time.time() + COOKIE_DAYS * 86400, "id": gid, "login": login,
                                             "avatar": str(user.get("avatar_url") or "")}
            self._save()
        log(f"[sign-in] GitHub sign-in: {login} ({gid})")
        return session, entry[1]

    def user(self, token):
        """The signed-in GitHub account for this cookie, while it is still allowed."""
        if not token or len(token) > 200:
            return None
        s = self.sessions.get(_hash(token))
        if not s or s["exp"] < time.time() or s["id"] not in self.config()["allowed_ids"]:
            return None
        return s

    def sphere(self, token, hostname):
        """The account the spherein.space gateway vouches for in X-Sphere-Auth on `hostname` (this site's own
        public name, never the request's Host), while it is allowed. Guest links are let in, read-only."""
        if not token:
            return None
        p = sphere_identity(token, None, guests=True, expect_host=hostname)
        if not p or str(p.get("sub")) not in self.config()["allowed_ids"]:
            return None
        # A guest link is signed with the owner's id: it may read manga, never see or change the owner's AniList.
        amr = p.get("amr") if isinstance(p.get("amr"), list) else []
        return {"id": str(p["sub"]), "login": str(p.get("login") or ""), "avatar": "", "sphere": True, "guest": "guest" in amr}

    def sign_out(self, token):
        with self.lock:
            if token and self.sessions.pop(_hash(token), None):
                self._save()

    def _save(self):
        save_json(self.file, self.sessions)


# ------------------------------------------------------------- AniList ----
# Titles, covers, search, trending and lists. Adult titles are never shown, and
# light novels are left out (there are no manga chapters to read for them).

ANILIST = "https://graphql.anilist.co"
anilist_pace = Pace(1.2)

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
    # A refused request (429 rate limit and the like) still carries "data" with every field null:
    # treat any error status as a failure, or callers would trip over the nulls.
    if data.get("errors") and (status >= 400 or not data.get("data")):
        if status == 404:
            raise Problem(404, "That title was not found.")
        raise Upstream(f"AniList: {str(data['errors'][0].get('message'))[:120]}")
    if status >= 400 and not data.get("data"):
        raise Upstream(f"AniList answered {status}")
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
    def make():
        query = f"""query ($q: String) {{ Page(page: 1, perPage: 30) {{ media(search: $q, type: MANGA, sort: SEARCH_MATCH,
          isAdult: false, format_not: NOVEL) {{ {MEDIA} }} }} }}"""
        return clean([shape(m) for m in anilist(query, {"q": q})["Page"]["media"]])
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
RELATION_ORDER = ["PREQUEL", "SEQUEL", "PARENT", "SIDE_STORY", "SPIN_OFF", "ALTERNATIVE", "ADAPTATION", "SUMMARY", "OTHER"]


def small(m, kind=""):
    t, c = m.get("title") or {}, m.get("coverImage") or {}
    return {"id": m["id"], "title": t.get("english") or t.get("romaji") or "", "format": m.get("format"), "type": m.get("type"),
            "year": (m.get("startDate") or {}).get("year"), "score": m.get("averageScore"),
            "cover": c.get("large") or c.get("medium") or "", "kind": kind}


def info(anilist_id):
    """One title, with its related titles and AniList's recommendations."""
    def make():
        raw = anilist(f"query ($id: Int) {{ Media(id: $id, type: MANGA) {{ {MEDIA} {INFO_EXTRA} }} }}", {"id": anilist_id}).get("Media")
        if not raw or raw.get("isAdult"):
            raise Problem(404, "That title was not found.")
        m = shape(raw)
        edges = [e for e in (raw.get("relations") or {}).get("edges") or []
                 if e.get("node") and e["node"].get("type") == "MANGA" and not e["node"].get("isAdult") and e["node"].get("format") != "NOVEL"]
        edges.sort(key=lambda e: RELATION_ORDER.index(e["relationType"]) if e["relationType"] in RELATION_ORDER else 99)
        m["related"] = [small(e["node"], e["relationType"].replace("_", " ").title()) for e in edges][:16]
        m["recommended"] = [small(n["mediaRecommendation"]) for n in (raw.get("recommendations") or {}).get("nodes") or []
                            if n.get("mediaRecommendation") and not n["mediaRecommendation"].get("isAdult")][:14]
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

ANILIST_FILE = NEWSMAP_ENV.parent / "data" / "anilist.json"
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
    if account and account.get("expiresAt"):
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
    entries = [{**e, "latest": (sources.get(str(e["id"])) or {}).get("latest")} for e in data["entries"]]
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
    for e in data["lists"]["CURRENT"]:
        e["latest"] = (sources.get(str(e["id"])) or {}).get("latest")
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


def mark_read(media_id, chapter):
    """Move AniList progress up to this chapter (never down). Planned, paused or dropped titles become
    Reading; reaching the last chapter of a finished title makes it Completed."""
    if not isinstance(chapter, int) or not 0 < chapter <= 100000:
        raise Problem(400, "Invalid chapter")
    q = "query ($m: Int) { Media(id: $m, type: MANGA) { chapters status mediaListEntry { status progress } } }"
    media = anilist_as_user(q, {"m": media_id}).get("Media")
    if not media:
        raise Problem(404, "That title was not found.")
    entry = media.get("mediaListEntry") or {}
    progress, current = entry.get("progress") or 0, entry.get("status")
    if progress >= chapter:
        return {"progress": progress, "status": current, "changed": False}
    total = media.get("chapters")
    if total and chapter >= total and media.get("status") in ("FINISHED", "CANCELLED"):
        status = "COMPLETED"
    elif current == "REPEATING":
        status = "REPEATING"
    else:
        status = "CURRENT"
    if DRY_RUN:
        log(f"[anilist] dry run: would set {media_id} to chapter {chapter} ({status}; was {progress}, {current or 'not listed'})")
        return {"progress": chapter, "status": status, "changed": True, "dry": True, "was": progress}
    mutation = "mutation ($m: Int, $p: Int, $s: MediaListStatus) { SaveMediaListEntry(mediaId: $m, progress: $p, status: $s) { progress status } }"
    saved = anilist_as_user(mutation, {"m": media_id, "p": chapter, "s": status})["SaveMediaListEntry"]
    if account := anilist_account():
        cache.drop(("reading", account["user"]["id"]), ("lists", account["user"]["id"]))
    log(f"[anilist] marked {media_id} chapter {chapter} ({saved.get('status')})")
    return {"progress": saved.get("progress"), "status": saved.get("status"), "changed": True}


# ------------------------------------------------------------ sources ----
# Which MangaDex / Weeb Central title an AniList id is, kept on disk
# (sources.json: {al id: {md, wc, at, latest}}).

sources = JsonStore("sources.json")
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
    """English chapters MangaDex itself hosts, one per chapter number (the group with the most chapters wins a tie)."""
    raw, offset, total = [], 0, None
    while total is None or offset < min(total, 5000):
        data = md_get(f"/manga/{manga_id}/feed", {
            "translatedLanguage[]": ["en"], "limit": 500, "offset": offset, "order[chapter]": "asc",
            "includes[]": ["scanlation_group"], "contentRating[]": MD_RATINGS + ["pornographic"],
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
        rows.append({"id": c["id"], "n": chapter_number(a.get("chapter")), "title": a.get("title") or "", "group": group,
                     "date": a.get("readableAt") or a.get("publishAt") or "", "pages": a.get("pages") or 0, "vol": a.get("volume") or ""})
    weight = {}
    for r in rows:
        weight[r["group"]] = weight.get(r["group"], 0) + 1
    best = {}
    for r in rows:
        key = r["n"] if r["n"] is not None else r["id"]
        old = best.get(key)
        if not old or (weight[r["group"]], r["date"]) > (weight[old["group"]], old["date"]):
            best[key] = r
    return list(best.values())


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


# ---- Weeb Central ----
WEEB = "https://weebcentral.com"
wc_pace = Pace(3)
wc_image_hosts = set()   # hosts a Weeb Central chapter pointed at: the only ones /img fetches for it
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
    html = wc_get(f"/series/{series_id}/full-chapter-list")
    rows = []
    for m in WC_ROW.finditer(html.replace('href="/chapters/', 'href="https://weebcentral.com/chapters/')):
        body = m[2]
        name = re.search(r'<span class="">([^<]+)</span>', body)
        name = unescape(name[1]).strip() if name else ""
        num = re.search(r"(\d+(?:\.\d+)?)\s*$", name)
        when = re.search(r'datetime="([^"]+)"', body)
        n = chapter_number(num[1]) if num else None
        rows.append({"id": m[1], "n": n, "title": "" if re.fullmatch(r"(Chapter|Episode)\s*[\d.]+", name) else name,
                     "group": "", "date": when[1] if when else "", "pages": 0, "vol": ""})
    rows.reverse()   # the site lists the newest first
    return rows


def wc_pages(chapter_id):
    html = wc_get(f"/chapters/{chapter_id}/images", {"is_prev": "False", "current_page": "1", "reading_style": "long_strip"})
    pages = [unescape(u) for u in re.findall(r'<img\s+src="(https://[^"]+)"[^>]*\salt="Page \d+"', html)]
    if not pages:
        raise Upstream("Weeb Central gave no pages")
    for u in pages:
        wc_image_hosts.add(urlsplit(u).netloc.lower())
    return {"pages": pages, "thumbs": pages, "expires": int(time.time()) + 3600}


# ---- both ----

def resolve(kind, al_id, titles, pick):
    """{match, candidates, chapters, error} for one source."""
    key = str(al_id)
    stored = (sources.get(key) or {})
    out = {"match": None, "candidates": [], "chapters": [], "error": None}
    try:
        if pick:
            match = {"id": pick, "title": "", "picked": True}
        elif stored.get(kind) and time.time() - stored.get(f"{kind}_at", 0) < MATCH_KEEP:
            match = stored[kind]   # a title not found is looked for again next time (with its candidates to pick from)
        else:
            match, out["candidates"] = (md_match if kind == "md" else wc_match)(al_id, titles)
            if match:
                match = {k: match[k] for k in ("id", "title") if k in match} | ({"slug": match["slug"]} if match.get("slug") else {})
            sources.update(key, **{kind: match, f"{kind}_at": time.time()})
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


# At most this many titles are looked up at the sources at once; more fail fast rather than queue up.
lookup_slots = threading.BoundedSemaphore(4)


def chapters(al_id, titles, picks, force=False):
    def make():
        if not lookup_slots.acquire(blocking=False):
            raise Problem(503, "Busy looking up other titles. Try again in a moment.")
        try:
            futures = {k: source_pool.submit(resolve, k, al_id, titles, picks.get(k)) for k in ("md", "wc")}
            found = {k: f.result() for k, f in futures.items()}
        finally:
            lookup_slots.release()
        top = {k: max((c["n"] for c in v["chapters"] if c["n"] is not None), default=-1) for k, v in found.items()}
        prefer = "md" if found["md"]["chapters"] and top["md"] >= top["wc"] else "wc" if found["wc"]["chapters"] else "md"
        latest = max(top.values())
        if latest >= 0 and not any(picks.values()):
            sources.update(str(al_id), latest={"n": label_of(latest), "src": "md" if top["md"] >= top["wc"] else "wc", "at": int(time.time())})
        return {"sources": found, "prefer": prefer}
    return cache.get(("chapters", al_id, picks.get("md"), picks.get("wc")), 600, make, force)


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
    for e in entries[:40]:
        latest = (sources.get(str(e["id"])) or {}).get("latest") or {}
        if e["id"] in warming or time.time() - latest.get("at", 0) < WARM_EVERY:
            continue
        warming.add(e["id"])
        titles = [t for t in dict.fromkeys([e.get("romaji"), e.get("english"), e.get("title")]) if t][:3]
        warm_pool.submit(_warm, e["id"], titles)


def _warm(al_id, titles):
    try:
        chapters(al_id, titles, {}, force=True)
    except Exception as ex:   # a background nicety: never worth more than a log line
        log(f"[warm] {al_id}: {type(ex).__name__}")
    finally:
        warming.discard(al_id)


# --------------------------------------------------------- image relay ----

RELAY_HOST = re.compile(r"[a-z0-9](?:[a-z0-9.-]{0,251}[a-z0-9])?")


def relay_allowed(url):
    try:
        parts = urlsplit(url)
        host = (parts.hostname or "").lower()
        parts.port   # raises ValueError for a port that is not a number
    except ValueError:
        return False
    # A plain DNS name only: no percent-escapes or other characters http.client would read differently.
    if parts.scheme != "https" or parts.username is not None or not RELAY_HOST.fullmatch(host):
        return False
    return host.endswith(".mangadex.network") or host == "uploads.mangadex.org" or host in wc_image_hosts


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """An allowed image host may not send the relay on somewhere else (another site, or this PC's own services)."""

    def redirect_request(self, *_args, **_kw):
        return None   # urllib then raises HTTPError for the 3xx


relay_opener = urllib.request.build_opener(_NoRedirect, _SharedTLS)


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
GITHUB_MARK = ('<svg viewBox="0 0 16 16" aria-hidden="true"><path fill="currentColor" d="M8 0C3.58 0 0 3.58 0 8c0 3.54 2.29 6.53 5.47 '
               '7.59.4.07.55-.17.55-.38 0-.19-.01-.82-.01-1.49-2.01.37-2.53-.49-2.69-.94-.09-.23-.48-.94-.82-1.13-.28-.15-.68-.52-.01-.53'
               '.63-.01 1.08.58 1.23.82.72 1.21 1.87.87 2.33.66.07-.52.28-.87.51-1.07-1.78-.2-3.64-.89-3.64-3.95 0-.87.31-1.59.82-2.15-.08-.2'
               '-.36-1.02.08-2.12 0 0 .67-.21 2.2.82.64-.18 1.32-.27 2-.27.68 0 1.36.09 2 .27 1.53-1.04 2.2-.82 2.2-.82.44 1.1.16 1.92.08 2.12'
               '.51.56.82 1.27.82 2.15 0 3.07-1.87 3.75-3.65 3.95.29.25.54.73.54 1.48 0 1.07-.01 1.93-.01 2.2 0 .21.15.46.55.38A8.013 8.013 '
               '0 0016 8c0-4.42-3.58-8-8-8z"/></svg>')


def message_page(title, text, link="/login", label="Try again", bad=False, alt=None):
    esc = lambda v: str(v).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;")  # noqa: E731
    return (f'<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, '
            f'initial-scale=1"><meta name="robots" content="noindex, nofollow"><meta name="theme-color" content="#1b1a18">'
            f'<title>{esc(title)} · Manga</title><link rel="icon" href="/icon.svg"><style>{PAGE_CSS}</style></head><body><main>{LOGO}'
            f'<h1>{esc(title)}</h1><p class="{"bad" if bad else ""}">{esc(text)}</p>'
            f'<a class="btn" href="{esc(link)}">{GITHUB_MARK if "auth/github" in link else ""}{esc(label)}</a>'
            + (f'<a class="alt" href="{esc(alt[0])}">{esc(alt[1])}</a>' if alt else "") + '</main></body></html>')


def safe_next(value):
    value = str(value or "")
    if not value.startswith("/") or value.startswith("//") or "\\" in value or len(value) > 500 or CONTROL.search(value):
        return "/"
    return value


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
    if etag not in _csp_memo:
        hashes = " ".join(f"'sha256-{base64.b64encode(hashlib.sha256(s).digest()).decode()}'" for s in INLINE_SCRIPT.findall(raw))
        _csp_memo.clear()
        _csp_memo[etag] = APP_CSP.format(hashes=hashes)
    return _csp_memo[etag]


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
        super().handle_error(request, client_address)


# Headers that only a request through the tunnel carries (Cloudflare's, and the gateway's X-Forwarded-*).
LOCAL_NEVER = ("Cf-Connecting-IP", "Cf-Ray", "Cf-Visitor", "X-Forwarded-For", "X-Forwarded-Host", "X-Sphere-Auth")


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

    def file(self, path, content_type, cache="private, max-age=86400"):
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
        return (loopback and self.headers.get("Host", "").lower() in self.server.local_hosts
                and not any(self.headers.get(h) for h in LOCAL_NEVER))

    def who(self):
        """The signed-in account; a request made on this PC itself (not through the tunnel) needs none."""
        if self.local():
            return {"login": "this PC", "local": True}
        gate = self.server.gate
        return gate.user(self.cookie(SESSION_COOKIE)) or gate.sphere(self.headers.get("X-Sphere-Auth"), self.server.hostname)

    def bad_framing(self):
        """A body this server would not read (any on GET/HEAD, chunked anywhere, or two lengths) would otherwise
        be taken for the next request on the connection: refuse it and hang up."""
        lengths = self.headers.get_all("Content-Length") or []
        if self.headers.get("Transfer-Encoding") is not None or len(lengths) > 1:
            return True
        return self.command != "POST" and bool(lengths) and lengths[0].strip() != "0"

    def cookie(self, name):
        for part in self.headers.get("Cookie", "").split(";"):
            key, _, value = part.strip().partition("=")
            if key == name:
                return value
        return ""

    @staticmethod
    def cookie_header(name, value, age):
        return f"{name}={value}; Max-Age={age}; Path=/; HttpOnly; Secure; SameSite=Lax"

    def redirect_uri(self):
        return f"https://{self.server.hostname}/auth/github/callback"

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
            try:
                self.json(500, {"error": "Something went wrong. Try again."})
            except Exception:
                self.close_connection = True
        finally:
            if self.command == "POST" and not self.body_read:   # its body is still on the connection
                self.close_connection = True

    def body(self):
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = -1
        if not 0 <= length <= 4096:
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
        gate, server = self.server.gate, self.server
        host = self.headers.get("Host", "").lower()
        if host not in server.hosts:
            self.close_connection = True
            return self.json(403, {"error": "forbidden"})
        url = urlsplit(self.path)
        path, query, method = url.path, parse_qs(url.query), self.command
        one = lambda name: (query.get(name) or [""])[0].strip()  # noqa: E731
        if method == "POST":
            origin = self.headers.get("Origin")
            if origin is not None and urlsplit(origin).netloc.lower() != host:
                self.close_connection = True
                return self.json(403, {"error": "forbidden"})
        elif path == "/healthz":
            return self.send(200, "ok")
        user = self.who()
        html = lambda text, status=200, extra=None: self.send(status, text, "text/html; charset=utf-8", extra)  # noqa: E731

        # ---- signing in ----
        if path == "/login" and method != "POST":
            nxt = safe_next(one("next"))
            if user:
                return self.send(303, extra={"Location": nxt})
            if not gate.ready():
                return html(message_page("Not set up", "GitHub sign-in needs github.json in the MangaViewer data folder.",
                                         "/.sphere/login", "Sign in with spherein.space", True), 503)
            return html(message_page("Manga", "Sign in to read and keep your AniList up to date on this device.",
                                     "/auth/github?" + urlencode({"next": nxt}), "Continue with GitHub",
                                     alt=("/.sphere/login", "Sign in with spherein.space")))
        if path == "/auth/github" and method != "POST":
            if user or not gate.ready():
                return self.send(303, extra={"Location": "/"})
            state, address = gate.begin(safe_next(one("next")), self.redirect_uri())
            return self.send(303, extra={"Location": address, "Set-Cookie": self.cookie_header(STATE_COOKIE, state, 600)})
        if path == "/auth/github/callback" and method != "POST":
            clear = self.cookie_header(STATE_COOKIE, "", 0)
            if one("error"):
                text = "The sign-in was cancelled on GitHub." if one("error") == "access_denied" else "GitHub did not finish the sign-in."
                return html(message_page("Sign-in cancelled", text, "/login", "Start again", True), 400, {"Set-Cookie": clear})
            try:
                token, nxt = gate.finish(one("state"), self.cookie(STATE_COOKIE), one("code"), self.redirect_uri())
            except Problem as e:
                return html(message_page("Could not sign in", e.text, "/login", "Start again", True), e.status, {"Set-Cookie": clear})
            except (Upstream, ValueError) as e:
                log(f"[sign-in] GitHub callback failed: {type(e).__name__}")
                return html(message_page("Could not sign in", "GitHub could not be reached. Try again in a moment.",
                                         "/login", "Start again", True), 502, {"Set-Cookie": clear})
            return self.send(303, extra={"Location": nxt, "Set-Cookie": [clear, self.cookie_header(SESSION_COOKIE, token, COOKIE_DAYS * 86400)]})
        if path in OPEN and method != "POST":
            return self.file(*OPEN[path], *(("no-cache",) if path == "/tv.js" else ()))
        if not user:
            if method == "POST":
                self.body()
            if method != "POST" and "text/html" in self.headers.get("Accept", ""):
                return self.send(303, extra={"Location": "/login?" + urlencode({"next": safe_next(self.path)})})
            return self.json(401, {"error": "Sign in first", "login": "/login"})

        if method == "POST":
            data = self.body()
            if path == "/api/logout":
                gate.sign_out(self.cookie(SESSION_COOKIE))
                return self.json(200, {"ok": True}, {"Set-Cookie": self.cookie_header(SESSION_COOKIE, "", 0)})
            if path == "/api/read":
                if user.get("guest"):
                    raise Problem(403, "A guest link cannot change AniList.")
                media_id, chapter = data.get("id"), data.get("ch")
                if not isinstance(media_id, int) or media_id <= 0:
                    raise Problem(400, "Unknown title")
                return self.json(200, mark_read(media_id, chapter))
            return self.json(404, {"error": "Not found"})

        # ---- the app ----
        if APP_PATHS.match(path):
            return self.file(WEB / "index.html", "text/html; charset=utf-8", "private, no-cache")
        if path == "/img":
            return self.relay(one("u"))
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
            picks = {"md": one("md") if UUID.fullmatch(one("md")) else None, "wc": one("wc") if ULID.fullmatch(one("wc")) else None}
            titles = []
            if not any(picks.values()):
                # The titles always come from AniList, never the request: a made-up title could otherwise
                # store a wrong match in sources.json for 14 days (and only real AniList ids get stored).
                m = info(int(one("id")))
                titles = [t for t in dict.fromkeys([m["romaji"], m["english"], m["title"]]) if t][:3]
            # A guest reads what is cached (or looks it up once); only the owner can make it look again.
            return self.json(200, chapters(int(one("id")), titles, picks, one("refresh") == "1" and not user.get("guest")))
        if path == "/api/pages":
            kind = one("src")
            if kind not in ("md", "wc"):
                raise Problem(400, "Unknown source")
            return self.json(200, pages(kind, one("cid"), one("saver") == "1", one("refresh") == "1" and not user.get("guest")))
        return self.json(404, {"error": "Not found"})

    def relay(self, target):
        """One page image, for a browser that could not get it from the source directly."""
        if not relay_allowed(target):
            return self.send(404, "Not found")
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
                data = r.read(IMAGE_MAX + 1)   # no length given: read whole (it has to be counted before it is sent)
                if len(data) > IMAGE_MAX:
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
    """Writes every thread's stack to the log while the whole process is frozen for 5 s."""
    import faulthandler
    try:
        sys.stderr.fileno()
    except (AttributeError, OSError, ValueError):
        return
    while True:
        faulthandler.dump_traceback_later(5, file=sys.stderr)
        time.sleep(1)


def main():
    global DRY_RUN
    parser = argparse.ArgumentParser(description="A manga tracker and reader for a phone browser.")
    parser.add_argument("--port", type=int, default=int(os.environ.get("MANGAVIEWER_PORT") or 8799))
    parser.add_argument("--hostname", default=os.environ.get("MANGAVIEWER_HOSTNAME") or "manga.spherein.space",
                        help="the public name the Cloudflare Tunnel serves this under")
    parser.add_argument("--dry-run", action="store_true", default=os.environ.get("MANGAVIEWER_DRY_RUN") == "1",
                        help="log AniList progress changes instead of sending them")
    args = parser.parse_args()
    DRY_RUN = args.dry_run
    server = Server(("127.0.0.1", args.port), Handler)
    server.hostname = args.hostname.strip().lower().strip(".")
    server.local_hosts = {f"127.0.0.1:{args.port}", f"localhost:{args.port}"}
    server.hosts = {server.hostname} | server.local_hosts
    server.gate = Gate()
    threading.Thread(target=watch_for_stalls, name="stall-watch", daemon=True).start()
    log(f"MangaViewer on http://127.0.0.1:{args.port} for https://{server.hostname}{' (dry run: AniList is not changed)' if DRY_RUN else ''}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
