# Copied from the sphere-auth gateway's clients/sphere_auth.py (its verifier).
r"""Trust the sphere-auth gateway's X-Sphere-Auth header in a Python site.

    from sphere_auth import identity
    who = identity(request.headers.get("x-sphere-auth"), request.headers.get("host"))
    if who and who["sub"] in ALLOWED_GITHUB_IDS: ...treat as signed in...

The key is %LOCALAPPDATA%\sphere-auth\shared.key (SPHERE_AUTH_KEY_FILE overrides).
Read on every call so a rotated key takes effect without a restart. No key file:
always None, so the site keeps working with its own sign-in only.
"""
import base64
import hashlib
import hmac
import json
import os
import time
from pathlib import Path

HEADER = "x-sphere-auth"


def _key():
    path = os.environ.get("SPHERE_AUTH_KEY_FILE") or str(Path(os.environ.get("LOCALAPPDATA", "~")) / "sphere-auth" / "shared.key")
    try:
        return bytes.fromhex(Path(path).expanduser().read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return None


def _b64(s):
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def identity(token, host, now=None):
    """The verified payload ({sub, login, host, amr, iat, exp}) or None."""
    key = _key()
    if not key or not isinstance(token, str):
        return None
    parts = token.split(".")
    if len(parts) != 3 or parts[0] != "v1":
        return None
    want = hmac.new(key, ("v1." + parts[1]).encode(), hashlib.sha256).digest()
    try:
        if not hmac.compare_digest(_b64(parts[2]), want):
            return None
        p = json.loads(_b64(parts[1]))
    except (ValueError, TypeError):
        return None
    now = time.time() if now is None else now
    host = (host or "").split(":")[0].lower()
    if p.get("host") != host or not p.get("exp", 0) >= now or p.get("iat", 0) > now + 30:
        return None
    return p
