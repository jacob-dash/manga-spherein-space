# Copied from the sphere-auth gateway's clients/sphere_auth.py (its verifier).
r"""Trust the sphere-auth gateway's X-Sphere-Auth header in a Python site.

    from sphere_auth import identity
    who = identity(request.headers.get("x-sphere-auth"), request.headers.get("host"))
    if who and who["sub"] in ALLOWED_GITHUB_IDS: ...treat as signed in...

Better, pin the site's own name instead of trusting the Host header:
    identity(token, None, expect_host="west.spherein.space")

Guest links: a guest's assertion carries the owner's "sub" with amr ["guest"]. They are
turned away (None) unless the site asks for them with guests=True, and then the site must
check "guest" in who["amr"] before anything a guest shouldn't do.

v2 (Ed25519) needs the `cryptography` package and reads %LOCALAPPDATA%\sphere-auth\signing.pub
(SPHERE_AUTH_PUBLIC_KEY_FILE overrides). It changes whenever the gateway restarts, so it is
read on every call. v1 (HMAC) reads %LOCALAPPDATA%\sphere-auth\shared.key (SPHERE_AUTH_KEY_FILE
overrides). No key file: always None, so the site keeps working with its own sign-in only.
"""
import base64
import hashlib
import hmac
import json
import os
import time
from pathlib import Path

HEADER = "x-sphere-auth"


def _data_file(env, name):
    return Path(os.environ.get(env) or str(Path(os.environ.get("LOCALAPPDATA", "~")) / "sphere-auth" / name)).expanduser()


def _shared_key():
    try:
        return bytes.fromhex(_data_file("SPHERE_AUTH_KEY_FILE", "shared.key").read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return None


def _public_key():
    try:
        from cryptography.hazmat.primitives.serialization import load_pem_public_key
        return load_pem_public_key(_data_file("SPHERE_AUTH_PUBLIC_KEY_FILE", "signing.pub").read_bytes())
    except Exception:  # no package, no file, bad file: no v2
        return None


def _b64(s):
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def _checked(version, body, sig):
    if version == "v1":
        key = _shared_key()
        if not key:
            return False
        want = hmac.new(key, ("v1." + body).encode(), hashlib.sha256).digest()
        return hmac.compare_digest(_b64(sig), want)
    if version == "v2":
        key = _public_key()
        if key is None:
            return False
        try:
            key.verify(_b64(sig), ("v2." + body).encode())
            return True
        except Exception:
            return False
    return False


def _norm(h):
    return (h or "").split(":")[0].lower()


def identity(token, host, now=None, guests=False, expect_host=None):
    """The verified payload ({sub, login, host, amr, iat, exp}) or None.

    expect_host: the site's own hostname (or a list of them). When given, the assertion
    must name one of those and the request's Host header (`host`) is not consulted, so a
    token minted for another site cannot be replayed here with a matching Host header.
    """
    if not isinstance(token, str):
        return None
    parts = token.split(".")
    if len(parts) != 3:
        return None
    try:
        if not _checked(parts[0], parts[1], parts[2]):
            return None
        p = json.loads(_b64(parts[1]))
    except (ValueError, TypeError):
        return None
    now = time.time() if now is None else now
    if expect_host:
        allowed = [_norm(h) for h in ([expect_host] if isinstance(expect_host, str) else expect_host)]
    else:
        allowed = [_norm(host)]
    if not isinstance(p, dict) or not p.get("host") or p.get("host") not in allowed or not p.get("exp", 0) >= now or p.get("iat", 0) > now + 30:
        return None
    # The gateway mints them for 60 s: anything claiming to live much longer was not made by it.
    try:
        if p["exp"] > now + 120 or p["exp"] - p["iat"] > 120:
            return None
    except (KeyError, TypeError):
        return None
    amr = p.get("amr")
    if not guests and (not isinstance(amr, list) or "guest" in amr):
        return None
    return p
