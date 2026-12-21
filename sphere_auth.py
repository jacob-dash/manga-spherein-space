# Generated from auth-spherein-space/clients/sphere_auth.py. Do not edit in place: change the canonical file and run npm run clients:sync there.
r"""Trust the sphere-auth gateway's X-Sphere-Auth header in a Python site.

    from sphere_auth import identity, is_guest
    who = identity(request.headers.get("x-sphere-auth"), None, expect_host="west.spherein.space")
    if who and who["sub"] in ALLOWED_GITHUB_IDS: ...treat as signed in...

expect_host (the site's own name, or a list of its names) is required: without it nobody is
signed in. The request's Host header is never used to decide which site an assertion is for
(the second argument is ignored, kept so existing calls read the same).

The header: v2.<base64url(JSON payload)>.<base64url(Ed25519 signature over "v2." + payload)>,
payload {sub, login, host, amr, iat, exp}. The gateway mints one per request, valid 60 s.
The old v1 (HMAC with a shared key) is refused: the gateway no longer has that key.

Guest links and People: a guest's assertion carries the owner's "sub" with "guest" in amr.
They are turned away (None) unless the site asks for them with guests=True, and then the site
must check is_guest(who) before anything a guest shouldn't do.

Needs the `cryptography` package. The public key is %LOCALAPPDATA%\sphere-auth\signing.pub
(SPHERE_AUTH_PUBLIC_KEY_FILE overrides); it is read again whenever the file's modification time
or size changes. A read that fails or finds no key keeps the last good keys (retried after 5 s).
No key file: always None. Clocks: an assertion is taken up to 30 s past its exp (CLOCK_SLACK).

The file may hold several PEM public keys (at most 8), one after the other: an assertion signed by
any of them is accepted. That is how the gateway's signing key is replaced without a moment where
sites refuse sign-ins (scripts/rotate-key.mjs in the gateway's repo).
"""
import base64
import json
import os
import re
import threading
import time
from pathlib import Path

HEADER = "x-sphere-auth"

_lock = threading.Lock()
_cache = {}  # path -> {"stamp": (mtime_ns, size), "ok", "keys", "at"}
_MAX_KEYS = 8
KEY_RETRY_S = 5.0
_clock = time.monotonic  # for the key retry; tests replace it
# Seconds an assertion is still taken past its exp, and may be issued ahead of this clock: the
# gateway's clock (WSL) and the site's (Windows) drift apart.
CLOCK_SLACK = 30
_PEM = re.compile(rb"-----BEGIN PUBLIC KEY-----.*?-----END PUBLIC KEY-----", re.S)


def _key_file():
    return Path(os.environ.get("SPHERE_AUTH_PUBLIC_KEY_FILE")
                or str(Path(os.environ.get("LOCALAPPDATA", "~")) / "sphere-auth" / "signing.pub")).expanduser()


def keys_from_pem(data):
    """The Ed25519 public keys in a PEM text (bytes), in order; anything else is skipped."""
    try:
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
        from cryptography.hazmat.primitives.serialization import load_pem_public_key
    except Exception:  # no package: no keys
        return []
    out = []
    for block in _PEM.findall(data or b""):
        try:
            k = load_pem_public_key(block)
        except Exception:
            continue
        if isinstance(k, Ed25519PublicKey):
            out.append(k)
        if len(out) >= _MAX_KEYS:
            break
    return out


def _public_keys():
    """The keys in the key file. A read that fails, comes up short of the file's size, or finds no
    key is never cached as the answer: the last good keys stay in use and the file is read again
    after KEY_RETRY_S (or at once when its time or size changes). Only a missing file drops them."""
    f = _key_file()
    name = str(f)
    try:
        st = f.stat()
        stamp = (st.st_mtime_ns, st.st_size)
    except (FileNotFoundError, NotADirectoryError):
        with _lock:
            _cache.pop(name, None)
        return []
    except OSError:  # EBUSY and the like: try reading anyway, below
        st, stamp = None, None
    t = _clock()
    with _lock:
        c = _cache.get(name)
        if c and c["stamp"] == stamp and (c["ok"] or abs(t - c["at"]) < KEY_RETRY_S):
            return c["keys"]
        keys = []
        if st is not None:
            try:
                data = f.read_bytes()
                if len(data) == st.st_size:
                    keys = keys_from_pem(data)
            except Exception:  # unreadable this time
                keys = []
        if keys:
            _cache[name] = {"stamp": stamp, "ok": True, "keys": keys}
        else:
            _cache[name] = {"stamp": stamp, "ok": False, "keys": c["keys"] if c else [], "at": t}
        return _cache[name]["keys"]


def _b64(s):
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def _norm(h):
    return str(h or "").split(":")[0].lower()


def is_guest(p):
    """True when a verified payload came from a guest link or a People member."""
    amr = p.get("amr") if isinstance(p, dict) else None
    return isinstance(amr, list) and "guest" in amr


def identity(token, host, now=None, guests=False, expect_host=None):
    """The verified payload ({sub, login, host, amr, iat, exp}) or None.

    expect_host: the site's own hostname (or a list of them), required: without it the
    answer is always None. The assertion must name one of those. `host` (the request's Host
    header in old calls) is ignored: whoever sends the request picks that header, so an
    assertion minted for another site could be replayed here under a matching Host.
    """
    if not isinstance(token, str):
        return None
    parts = token.split(".")
    if len(parts) != 3 or parts[0] != "v2" or not parts[1] or not parts[2]:
        return None
    keys = _public_keys()
    if not keys:
        return None
    try:
        sig, signed = _b64(parts[2]), ("v2." + parts[1]).encode()
    except Exception:
        return None
    good = False
    for key in keys:
        try:
            key.verify(sig, signed)
            good = True
            break
        except Exception:
            continue
    if not good:
        return None
    try:
        p = json.loads(_b64(parts[1]))
    except Exception:
        return None
    now = time.time() if now is None else now
    if not expect_host:
        return None
    allowed = [_norm(h) for h in ([expect_host] if isinstance(expect_host, str) else expect_host)]
    if not allowed or "" in allowed:
        return None
    if not isinstance(p, dict) or not isinstance(p.get("host"), str) or _norm(p["host"]) not in allowed:
        return None
    exp, iat = p.get("exp"), p.get("iat")
    if not all(isinstance(x, (int, float)) and not isinstance(x, bool) for x in (exp, iat)):
        return None
    # The gateway mints them for 60 s: anything claiming to live much longer was not made by it.
    if not (exp >= now - CLOCK_SLACK and iat <= now + CLOCK_SLACK and exp <= now + 120 and exp - iat <= 120):
        return None
    if not isinstance(p.get("amr"), list):
        return None
    if not guests and is_guest(p):
        return None
    return p


# ---------- api.<domain> opt-in (api_routes) ----------
# The API gateway calls a site as the key's owner with amr ["api"] (["api", "write"] for a write the
# key was allowed to make). A site that wants to answer some of those lists them:
#     API_ROUTES = ["/api/stats", "/api/items", "POST /api/items/*/skip"]
#     if not amr_allows(who, request.method, request.path, API_ROUTES): ...refuse...
# - A plain path is GET (and HEAD) only. A method in front ("POST /x") allows that method, and only
#   when amr also has "write".
# - "*" stands for exactly one path segment of letters, digits, "_" or "-" (1 to 128 of them), so
#   nothing like "..", "%2e" or "%2f" can stand in for it. Anything else must match exactly,
#   compared against the path the site routes on (no query string, no trailing-slash tidying).
# - Everything not listed still needs a security key: amr "hwk" and no "api". An API assertion
#   never counts as a security-key session, whatever else its amr says.
# With no api_routes this is the plain "signed in with a security key" check.
_API_SEGMENT = re.compile(r"[A-Za-z0-9_-]{1,128}")
_API_ENTRY = re.compile(r"(?:([A-Za-z]+)\s+)?(/\S*)")


def _amr(p):
    amr = p.get("amr") if isinstance(p, dict) else None
    return amr if isinstance(amr, list) else None


def is_api(p):
    """True when the payload is the API gateway calling for an API key (amr has "api")."""
    return "api" in (_amr(p) or [])


def api_route_matches(entry, method, path):
    m = _API_ENTRY.fullmatch(str(entry or "").strip())
    if not m:
        return False
    want, have = (m.group(1) or "GET").upper(), str(method or "").upper()
    if not (have == want or (want == "GET" and have == "HEAD")):
        return False
    a, b = m.group(2).split("/"), str(path or "").split("?")[0].split("/")
    return len(a) == len(b) and all(
        (_API_SEGMENT.fullmatch(y) is not None) if x == "*" else x == y for x, y in zip(a, b))


def amr_allows(p, method="GET", path="", api_routes=()):
    """True when this verified payload may make this request: a security-key session ("hwk"), or the
    API gateway on a route listed in api_routes (see above)."""
    amr = _amr(p)
    if amr is None:
        return False
    if "api" not in amr:
        return "hwk" in amr
    if str(method or "").upper() not in ("GET", "HEAD") and "write" not in amr:
        return False
    routes = [api_routes] if isinstance(api_routes, str) else list(api_routes or ())
    return any(api_route_matches(e, method, path) for e in routes)
