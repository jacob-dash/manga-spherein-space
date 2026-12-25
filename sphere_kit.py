# Generated from auth-spherein-space/clients/sphere_kit.py. Do not edit in place: change the canonical file and run npm run clients:sync there.
"""sphere-kit: the shared storage and wire helpers every spherein.space Python app uses (see docs/conventions.md).

One canonical copy per language (sphere-kit.mjs, sphere_kit.py, rust/sphere_kit.rs), vendored by clients:sync.
Standard library only.

    write_atomic(path, data, mode=0o666)   unique temp file (created with mode, e.g. 0o600 for secrets) + fsync +
                                   os.replace, retried while Windows holds the target
    write_json(path, value, pretty=False)   compact UTF-8 JSON through write_atomic
    read_json(path, default=None)  parsed value, or default when the file is missing or unreadable
    read_json_state(path)          (state, value, copy): state "ok", "missing", "corrupt" or "unreadable". A corrupt
                                   file is left in place and copied once to <file>.bad-<mtime ms>, so the app can
                                   write a fresh one without losing it
    gzip_old(dir, exts=..., utc=False)   gzip finished log files (not written since midnight, local or UTC); a plain
                                   file written after its .gz is added to it as another gzip member: the old .gz and
                                   the new member go to a temp file that replaces it, so a failure leaves it intact
    read_lines(path)               lines of a .jsonl or .jsonl.gz file
    health(ok=True, **extra)       the /healthz body: {"ok": ..., **extra}
    request_line(method, route, status, ms, traceparent=None)
                                   one request as a log line: "request GET /api/leads/:id 500 12ms trace_id=<32 hex>".
                                   route is the route's template, never the address asked for: a query is cut off and
                                   segments that look like values become :x, but a plain word (/u/jane) would stay
    now_ms(), iso(ms)              storage timestamps are integer ms; wire timestamps are ISO 8601 UTC
    connect_sqlite(path)           sqlite3 connection with WAL, synchronous=NORMAL, busy timeout, foreign keys
    migrate(conn, steps)           run schema steps past PRAGMA user_version, one transaction each
    build_info(src_dir=None)       which build runs, for /healthz "build": {commit, dirty, built_at, source}. From env
                                   SPHERE_BUILD (JSON, set in images; source "env"), else git in src_dir (default: this
                                   file's folder; source "git"), else all None (source "none"). Cached per folder.
"""
from __future__ import annotations

import datetime as _dt
import gzip
import json
import math
import os
import re
import sqlite3
import subprocess
import sys
import time
import uuid
from pathlib import Path

_BUSY = (PermissionError,)


def write_atomic(path, data: bytes | str, mode: int = 0o666) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
    if isinstance(data, str):
        data = data.encode("utf-8")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), mode)
    with os.fdopen(fd, "wb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    for i in range(21):
        try:
            os.replace(tmp, path)
            return
        except _BUSY:
            # A reader (antivirus, backup, another process) can hold the target for a moment on Windows.
            if i == 20:
                try:
                    tmp.unlink()
                except OSError:
                    pass
                raise
            time.sleep(0.025 * (i + 1))


def write_json(path, value, pretty: bool = False) -> None:
    if pretty:
        text = json.dumps(value, ensure_ascii=False, indent=2) + "\n"
    else:
        text = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    write_atomic(path, text)


def read_json_state(path):
    try:
        with open(path, "rb") as f:
            raw = f.read()
    except FileNotFoundError:
        return ("missing", None, None)
    except OSError:
        return ("unreadable", None, None)
    try:
        return ("ok", json.loads(raw.decode("utf-8")), None)
    except ValueError:  # bad JSON or bad UTF-8
        return ("corrupt", None, _keep_bad_copy(Path(path), raw))


def _keep_bad_copy(path: Path, raw: bytes):
    """Copies a corrupt file to <file>.bad-<mtime ms>, once per version (the same mtime is not copied again)."""
    try:
        copy = path.with_name(f"{path.name}.bad-{path.stat().st_mtime_ns // 1_000_000}")
        if not copy.exists():
            copy.write_bytes(raw)
            print(f"sphere-kit: {path} is not valid JSON; kept a copy as {copy}", file=sys.stderr)
        return str(copy)
    except OSError:
        return None


def read_json(path, default=None):
    state, value, _copy = read_json_state(path)
    return value if state == "ok" else default


def gzip_old(directory, exts=(".jsonl", ".log", ".ndjson"), level: int = 6, utc: bool = False) -> int:
    """Logs are plain for the current day and gzipped once finished (JSON lines compress ~8-12x).

    A .gz may hold several gzip members (gzip.open and zlib read them as one stream), so lines written after a day
    was gzipped are appended to it instead of replacing it."""
    now = _dt.datetime.now(_dt.timezone.utc) if utc else _dt.datetime.now().astimezone()
    today = now.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
    done = 0
    try:
        entries = list(os.scandir(directory))
    except OSError:
        return 0
    for e in entries:
        if not e.is_file() or os.path.splitext(e.name)[1] not in exts:
            continue
        try:
            st = e.stat()
            if st.st_mtime >= today:
                continue
            with open(e.path, "rb") as f:
                gz = gzip.compress(f.read(), compresslevel=level)
            if os.path.exists(e.path + ".gz"):
                # Old members + the new one into a temp file that replaces the .gz: never appended in place.
                with open(e.path + ".gz", "rb") as old:
                    gz = old.read() + gz
            write_atomic(e.path + ".gz", gz)
            os.utime(e.path + ".gz", (st.st_atime, st.st_mtime))
            os.unlink(e.path)
            done += 1
        except OSError:
            continue  # still open elsewhere: next pass
    return done


def read_lines(path) -> list[str]:
    path = str(path)
    opener = gzip.open if path.endswith(".gz") else open
    with opener(path, "rt", encoding="utf-8") as f:
        return [line.rstrip("\n") for line in f if line.strip()]


def health(ok: bool = True, **extra) -> dict:
    return {"ok": bool(ok), **extra}


# The same cleaning as route_of/trace_of in sphere_errors.py (each file is vendored on its own); clients/kit-vectors.json.
_SEGMENT = re.compile(r"(?:[a-z][a-z._-]{0,23}|:[A-Za-z_]{1,24}|\{\*?[A-Za-z_]{1,24}\}|\*)\Z")
_TRACE = re.compile(r"[0-9a-f]{2}-([0-9a-f]{32})-[0-9a-f]{16}-[0-9a-f]{2}\Z")


def request_line(method, route, status, ms, traceparent=None) -> str:
    path = re.split(r"[?#]", str(route or ""), maxsplit=1)[0]
    path = "/".join(s if not s or _SEGMENT.match(s) else ":x" for s in path.split("/")[:9])[:160]
    method = method if re.match(r"[A-Z]{3,7}\Z", str(method or "")) else "-"
    status = int(status) if isinstance(status, int) and 100 <= status <= 599 else "-"
    trace = _TRACE.match(str(traceparent or ""))
    tail = f" trace_id={trace.group(1)}" if trace and trace.group(1).strip("0") else ""
    ms = max(0, int(ms)) if isinstance(ms, (int, float)) and math.isfinite(ms) else 0
    return f"request {method} {path or '-'} {status} {ms}ms{tail}"


def now_ms() -> int:
    return time.time_ns() // 1_000_000


def iso(ms: int | float | None = None) -> str:
    ms = now_ms() if ms is None else ms
    return _dt.datetime.fromtimestamp(ms / 1000, _dt.timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def connect_sqlite(path, **kw) -> sqlite3.Connection:
    conn = sqlite3.connect(str(path), timeout=10, **kw)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA busy_timeout=10000")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def migrate(conn: sqlite3.Connection, steps) -> int:
    """steps: list of SQL scripts or callables(conn); step N (1-based) runs once, when user_version < N."""
    have = conn.execute("PRAGMA user_version").fetchone()[0]
    for n, step in enumerate(steps, start=1):
        if n <= have:
            continue
        with conn:
            if callable(step):
                step(conn)
            else:
                conn.executescript(step)
            conn.execute(f"PRAGMA user_version={n}")
        have = n
    return have


# Build identity. Git flags: a CRLF checkout or a 9p mount's file modes must not count as changes.
_GIT_FLAGS = ["-c", "core.autocrlf=true", "-c", "core.filemode=false"]
_HEX = re.compile(r"^([0-9a-f]{40}|[0-9a-f]{64})$")
_builds: dict[str, dict] = {}


def _build_from_env(text: str):
    try:
        v = json.loads(text)
    except ValueError:
        return None
    if not isinstance(v, dict):
        return None
    commit = v.get("commit")
    commit = commit.lower() if isinstance(commit, str) and _HEX.match(commit.lower()) else None
    dirty = v.get("dirty") if isinstance(v.get("dirty"), bool) else None
    built_at = v.get("built_at") if isinstance(v.get("built_at"), str) and v.get("built_at") else None
    return {"commit": commit, "dirty": dirty, "built_at": built_at, "source": "env"}


def _git(directory: str, args: list[str]):
    try:
        r = subprocess.run(
            ["git", *_GIT_FLAGS, *args], cwd=directory, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, timeout=1.0, env={**os.environ, "GIT_OPTIONAL_LOCKS": "0"},
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return r.stdout.decode("utf-8", "replace") if r.returncode == 0 else None


def build_info(src_dir=None) -> dict:
    key = os.path.abspath(str(src_dir) if src_dir is not None else os.path.dirname(os.path.abspath(__file__)))
    if key in _builds:
        return dict(_builds[key])
    info = _build_from_env(os.environ["SPHERE_BUILD"]) if os.environ.get("SPHERE_BUILD") else None
    if info is None:
        head = (_git(key, ["rev-parse", "HEAD"]) or "").strip().lower()
        if _HEX.match(head):
            status = _git(key, ["status", "--porcelain", "--untracked-files=no"])
            dirty = None if status is None else status.strip() != ""
            info = {"commit": head, "dirty": dirty, "built_at": None, "source": "git"}
    if info is None:
        info = {"commit": None, "dirty": None, "built_at": None, "source": "none"}
    _builds[key] = info
    return dict(info)
