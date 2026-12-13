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
(SPHERE_AUTH_PUBLIC_KEY_FILE overrides); the gateway writes a new one on every start, so it is
read again whenever the file's modification time changes. No key file: always None.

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
_cache = {}  # path -> (mtime_ns, [keys])
_MAX_KEYS = 8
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
    f = _key_file()
    try:
        m = f.stat().st_mtime_ns
    except OSError:
        return []
    with _lock:
        c = _cache.get(str(f))
        if c and c[0] == m:
            return c[1]
        try:
            keys = keys_from_pem(f.read_bytes())
        except Exception:  # unreadable: no keys
            keys = []
        _cache[str(f)] = (m, keys)
        return keys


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
    if not (exp >= now and iat <= now + 30 and exp <= now + 120 and exp - iat <= 120):
        return None
    if not isinstance(p.get("amr"), list):
        return None
    if not guests and is_guest(p):
        return None
    return p
