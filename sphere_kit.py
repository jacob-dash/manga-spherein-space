# Generated from auth-spherein-space/clients/sphere_kit.py. Do not edit in place: change the canonical file and run npm run clients:sync there.
"""sphere-kit: the shared storage and wire helpers every spherein.space Python app uses (see docs/conventions.md).

One canonical copy per language (sphere-kit.mjs, sphere_kit.py, rust/sphere_kit.rs), vendored by clients:sync.
Standard library only.

    write_atomic(path, data, mode=0o666)   unique temp file (created with mode, e.g. 0o600 for secrets) + fsync +
                                   os.replace, retried while Windows holds the target
    write_json(path, value, pretty=False)   compact UTF-8 JSON through write_atomic
    read_json(path, default=None)  parsed value, or default when the file is missing or unreadable
    gzip_old(dir, exts=..., utc=False)   gzip finished log files (not written since midnight, local or UTC); a plain
                                   file written after its .gz is appended to it as another gzip member, never over it
    read_lines(path)               lines of a .jsonl or .jsonl.gz file
    health(ok=True, **extra)       the /healthz body: {"ok": ..., **extra}
    now_ms(), iso(ms)              storage timestamps are integer ms; wire timestamps are ISO 8601 UTC
    connect_sqlite(path)           sqlite3 connection with WAL, synchronous=NORMAL, busy timeout, foreign keys
    migrate(conn, steps)           run schema steps past PRAGMA user_version, one transaction each
"""
from __future__ import annotations

import datetime as _dt
import gzip
import json
import os
import sqlite3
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


def read_json(path, default=None):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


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
                with open(e.path + ".gz", "ab") as out:
                    out.write(gz)
            else:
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
