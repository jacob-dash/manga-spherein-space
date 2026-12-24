# Generated from auth-spherein-space/clients/sphere_errors.py. Do not edit in place: change the canonical file and run npm run clients:sync there.
"""sphere-errors: records an app's unhandled errors, one row per distinct problem (see docs/errors.md).

One canonical copy per language (sphere-errors.mjs, sphere_errors.py, rust/sphere_errors.rs), vendored by clients:sync.
Standard library only; the app hands in its own database.

    errors = Errors("west", run, build=commit, messages=True, spool=path, root=app_folder)
        run(sql, params)   executes one statement and commits, through the app's own pool ("%s" placeholders). Raise on
                           failure. None: nothing is recorded.
    errors.start()         makes the table when it is missing (in the background) and picks up a crash's spool file
    errors.report(exc, method="GET", route="/api/x/:id", traceparent=...)
                           never raises, never waits. `route` is the template, not the path that was asked for.
    errors.install()       also records errors that end a thread or the process (the previous hooks still run)
    errors.stats()         {"waiting", "dropped", "written", "failing"}
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sys
import threading
import time
import traceback

MAX_WAITING = 50        # distinct problems held in memory
MAX_PER_MINUTE = 60     # reports looked at; the rest are dropped
FIRST_WAIT = 2.0        # seconds from a report to its write, so a burst is one statement
RETRY_WAIT = 5.0        # after a failed write, doubling to RETRY_MAX
RETRY_MAX = 300.0
KEEP_DAYS = 90
SPOOL_MAX = 256 * 1024

SCHEMA = """
create table if not exists sphere_errors (
  fingerprint text primary key,
  app text not null,
  kind text not null,
  message text not null default '',
  frames text not null default '',
  route text not null default '',
  count bigint not null default 0,
  first_seen_ms bigint not null,
  last_seen_ms bigint not null,
  first_build text,
  last_build text,
  trace_id text,
  resolved_ms bigint,
  reopened_ms bigint,
  reopens integer not null default 0
)"""
GRANT = """
do $$ begin
  if current_user <> 'nova' and exists (select 1 from pg_roles where rolname = 'nova') then
    if not has_table_privilege('nova', 'sphere_errors', 'select') then
      grant select on sphere_errors to nova;
    end if;
    if not has_column_privilege('nova', 'sphere_errors', 'resolved_ms', 'update') then
      grant update (resolved_ms) on sphere_errors to nova;
    end if;
  end if;
end $$"""
UPSERT = """
insert into sphere_errors as e (fingerprint, app, kind, message, frames, route, count, first_seen_ms, last_seen_ms,
                                first_build, last_build, trace_id)
select r.fingerprint, r.app, r.kind, r.message, r.frames, r.route, r.count, r.first_seen_ms, r.last_seen_ms,
       r.build, r.build, r.trace_id
from jsonb_to_recordset($1::text::jsonb) as r(fingerprint text, app text, kind text, message text, frames text,
     route text, count bigint, first_seen_ms bigint, last_seen_ms bigint, build text, trace_id text)
where exists (select 1 from sphere_errors x where x.fingerprint = r.fingerprint)
   or (select count(*) from sphere_errors) < 1000
order by r.fingerprint
on conflict (fingerprint) do update set
  count = e.count + excluded.count,
  message = excluded.message,
  frames = excluded.frames,
  route = excluded.route,
  last_seen_ms = greatest(e.last_seen_ms, excluded.last_seen_ms),
  last_build = coalesce(excluded.last_build, e.last_build),
  trace_id = coalesce(excluded.trace_id, e.trace_id),
  reopened_ms = case when excluded.last_seen_ms > e.resolved_ms then excluded.last_seen_ms else e.reopened_ms end,
  reopens = e.reopens + case when excluded.last_seen_ms > e.resolved_ms then 1 else 0 end,
  resolved_ms = case when excluded.last_seen_ms > e.resolved_ms then null else e.resolved_ms end"""
PRUNE = """
delete from sphere_errors where last_seen_ms < $1::text::bigint
   or fingerprint in (select fingerprint from sphere_errors order by last_seen_ms desc offset 500)"""

# ---- scrubbing (the same steps in all three languages; clients/errors-vectors.json) ----
_AFTER_COLON = {"bearer", "basic", "token", "password", "passwd", "pwd", "secret", "key", "apikey", "api_key", "api-key",
                "cookie", "cookies", "authorization", "session", "user", "username", "login", "name", "email", "phone",
                "address"}
_NEXT_WORD = {"bearer", "basic", "password", "passwd", "pwd", "secret", "cookie", "authorization", "user", "username",
              "login"}
_CODE = re.compile(r"(?:[A-Za-z_]+::[A-Za-z_]+\(\)|None|Some|Ok|Err)\Z")
_EDGE = "()[]{}<>,;:.!?"
_PIECES = re.compile(r"[:,;()|\[\]{}<>&]")
_TOKEN = re.compile(r"[A-Za-z0-9_\-+/=.~]+\Z")
_SIX = re.compile(r"[0-9A-Fa-f:.\[\]]+\Z")
_NAME = re.compile(r"[A-Za-z_.()\[\]\-]{1,40}\Z")
_DIGITS = re.compile(r"[0-9]+")
_CLOSER = {'"': '"', "'": "'", "`": "`", "\u201c": "\u201d", "\u2018": "\u2019"}


def _word(c):
    return c.isascii() and c.isalnum()


def _unquote(s):
    out, i = [], 0
    while i < len(s):
        c = s[i]
        close = _CLOSER.get(c)
        if close is None or (c == "'" and i and _word(s[i - 1])):
            out.append(c)
            i += 1
            continue
        j = i + 1
        while j < len(s):
            if s[j] == "\\":
                j += 2
                continue
            if s[j] == close and not (c == "'" and j + 1 < len(s) and _word(s[j + 1])):
                break
            j += 1
        inside = s[i + 1:j]
        out.append(f"`{inside}`" if c == "`" and j < len(s) and _CODE.match(inside) else " <str> ")
        i = j + 1
    return "".join(out)


def _token(piece):
    if not _TOKEN.match(piece):
        return False
    runs = len(_DIGITS.findall(piece))
    letters = any(c.isalpha() for c in piece)
    return len(piece) >= 40 or (letters and ((len(piece) >= 20 and runs >= 1) or (len(piece) >= 8 and runs >= 2)))


def scrub(text) -> str:
    """The first line of an error message without what it may quote. At most 200 characters."""
    text = str(text or "")[:1000]
    text = re.split(r"[\r\n]", text, maxsplit=1)[0]
    out, in_paren, hide = [], False, False
    for w in re.split(r"[ \t]+", _unquote(text)):
        if not w:
            continue
        if in_paren:
            in_paren = ")" not in w
            continue
        core = w.strip(_EDGE)
        label = core.lower()
        if hide:
            hide = label in _NEXT_WORD
            out.append("<v>")
            continue
        if w == "<str>" or not any(_word(c) for c in w):
            if w in (",", ";", ".", ":"):
                continue
            out.append(w)
            continue
        if "://" in w:
            out.append("<url>")
        elif "@" in w:
            out.append("<addr>")
        elif "=" in w:
            name, _, rest = w.partition("=")
            out.append((name if _NAME.match(name) else "<v>") + "=<v>")
            in_paren = rest.startswith("(") and ")" not in rest
            hide = not rest
            continue
        elif w.endswith(":") and label in _AFTER_COLON:
            out += [w, "<v>"]
            break
        elif w.count(":") >= 2 and _SIX.match(w.strip("(){}<>,;.!?").split("%")[0]):
            out.append("<ip>")
        elif any(_token(p) for p in _PIECES.split(w.strip("."))):
            out.append("<token>")
        elif "/" in w or "\\" in w:
            out.append("<path>")
        elif ":" in w and w.partition(":")[0].strip(_EDGE).lower() in _AFTER_COLON:
            out.append(w.partition(":")[0] + ":<v>")
        else:
            out.append(_DIGITS.sub("N", w))
        hide = label in _NEXT_WORD
    return " ".join(out)[:200]


_SEGMENT = re.compile(r"(?:[a-z][a-z._-]{0,23}|:[A-Za-z_]{1,24}|\{\*?[A-Za-z_]{1,24}\}|\*)\Z")


def route_of(method, path) -> str:
    path = re.split(r"[?#]", str(path or ""), maxsplit=1)[0]
    if not path:
        return ""
    segments = [s if not s or _SEGMENT.match(s) else ":x" for s in path.split("/")[:9]]
    method = str(method or "")
    return ((method + " " if re.match(r"[A-Z]{3,7}\Z", method) else "") + "/".join(segments))[:160]


_TRACE = re.compile(r"[0-9a-f]{2}-([0-9a-f]{32})-[0-9a-f]{16}-[0-9a-f]{2}\Z")


def trace_of(traceparent):
    m = _TRACE.match(str(traceparent or ""))
    return m.group(1) if m and m.group(1).strip("0") else None


def _clean(text, limit):
    return re.sub(r"[^A-Za-z0-9_.:<>$\[\]-]", "", str(text))[:limit]


def _kind(exc):
    code = getattr(exc, "sqlstate", None)
    if code is None and isinstance(exc, OSError):
        import errno
        code = errno.errorcode.get(exc.errno)
    code = code if isinstance(code, str) and re.match(r"[A-Z0-9_]{2,40}\Z", code) else ""
    return _clean(type(exc).__name__, 80) + (f"[{code}]" if code else "")


def _frames(exc, root):
    """[(file, function, line)], the raising frame first; the app's own code when there is any."""
    found = [(f.f_code.co_filename, f.f_code.co_name, line) for f, line in traceback.walk_tb(exc.__traceback__)][-40:]
    found.reverse()
    root = os.path.normcase(os.path.abspath(root)) + os.sep if root else ""
    own = [f for f in found if root and os.path.normcase(os.path.abspath(f[0])).startswith(root)
           and "site-packages" not in f[0]]
    return [(_clean(os.path.basename(f), 60), _clean(name, 60), line) for f, name, line in (own or found)[:5]]


class Errors:
    def __init__(self, app, run, build=None, messages=True, spool=None, root=None, clock=time.time):
        self.app, self.run, self.messages, self.spool, self.root, self.clock = app, run, messages, spool, root, clock
        self.build = _clean(build, 12) if build else None
        self.waiting: dict[str, dict] = {}
        self.dropped = self.written = 0
        self.failing = False
        self.cond = threading.Condition()
        self.thread = None
        self.ready = False
        self.wanted = False                 # start() asks for the table before the first error
        self.window = (0, 0)                # minute, reports looked at in it
        self.pruned = 0.0
        self.inside = threading.local()     # set while this thread runs the helper itself

    # ---- taking a report (the app's thread) ----
    def report(self, exc, method="", route="", traceparent=None) -> None:
        if self.run is None or getattr(self.inside, "busy", False):
            return
        self.inside.busy = True
        try:
            if self._admit():
                self._add(self._row(exc, method, route, traceparent))
                self._wake()
        except Exception:   # noqa: BLE001 - never the app's problem
            self.dropped += 1
        finally:
            self.inside.busy = False

    def _admit(self):
        minute = int(self.clock() // 60)
        with self.cond:
            at, n = self.window
            n = n + 1 if at == minute else 1
            self.window = (minute, n)
            if n > MAX_PER_MINUTE:
                self.dropped += 1
                return False
        return True

    def _row(self, exc, method, route, traceparent):
        kind, frames, route = _kind(exc), _frames(exc, self.root), route_of(method, route)
        try:
            message = scrub(exc) if self.messages else ""
        except Exception:   # noqa: BLE001 - an exception whose __str__ fails
            message = ""
        place = "|".join(f"{f}:{name}" for f, name, _ in frames)
        if not frames:
            place = f"{route}|{message}"
        elif frames[0][1] == "<lambda>":
            place += f"|{route}"
        now = int(self.clock() * 1000)
        return {"fingerprint": hashlib.sha256(f"{self.app}\n{kind}\n{place}".encode()).hexdigest()[:32],
                "app": self.app, "kind": kind, "message": message,
                "frames": "\n".join(f"{f}:{name}:{line}" for f, name, line in frames), "route": route, "count": 1,
                "first_seen_ms": now, "last_seen_ms": now, "build": self.build, "trace_id": trace_of(traceparent)}

    def _add(self, row):
        with self.cond:
            old = self.waiting.get(row["fingerprint"])
            if old:
                row = {**old, **row, "count": old["count"] + row["count"],
                       "first_seen_ms": min(old["first_seen_ms"], row["first_seen_ms"]),
                       "last_seen_ms": max(old["last_seen_ms"], row["last_seen_ms"]),
                       "trace_id": row["trace_id"] or old["trace_id"]}
            elif len(self.waiting) >= MAX_WAITING:
                self.dropped += row["count"]
                return
            self.waiting[row["fingerprint"]] = row

    def _wake(self):
        with self.cond:
            if self.thread is None:
                self.thread = threading.Thread(target=self._loop, name="sphere-errors", daemon=True)
                self.thread.start()
            self.cond.notify()

    # ---- writing (its own thread) ----
    def start(self):
        if self.run is None:
            return self
        try:
            self._read_spool()
            self.wanted = True
            self._wake()
        except Exception:   # noqa: BLE001
            pass
        return self

    def _loop(self):
        self.inside.busy = True   # nothing that goes wrong on this thread is reported
        wait = RETRY_WAIT
        while True:
            with self.cond:
                while not self.waiting and not (self.wanted and not self.ready):
                    self.cond.wait()
            time.sleep(FIRST_WAIT)
            if self.flush():
                wait = RETRY_WAIT
            else:
                time.sleep(wait)
                wait = min(wait * 2, RETRY_MAX)

    def flush(self) -> bool:
        """One write of everything waiting; False when it failed (the rows stay)."""
        with self.cond:
            batch, self.waiting = self.waiting, {}
        try:
            if not self.ready:
                self.run(SCHEMA, ())
                self.run(GRANT, ())
                self.ready = True
            if batch:
                self.run(UPSERT.replace("$1", "%s"), (json.dumps(list(batch.values())),))
                self.written += len(batch)
            self.failing = False
        except Exception:   # noqa: BLE001 - silent: the database is away, the app says so itself
            self.failing = True
            for row in batch.values():
                self._add(row)
            return False
        if self.clock() - self.pruned >= 3600:
            self.pruned = self.clock()
            try:
                self.run(PRUNE.replace("$1", "%s"), (str(int((self.clock() - KEEP_DAYS * 86400) * 1000)),))
            except Exception:   # noqa: BLE001 - next hour
                pass
        return True

    def stats(self):
        return {"waiting": len(self.waiting), "dropped": self.dropped, "written": self.written, "failing": self.failing}

    # ---- crashes ----
    def install(self):
        """Records what ends a thread or the process; the hooks that were there still run."""
        before_thread, before_main = threading.excepthook, sys.excepthook

        def on_thread(args):
            if args.exc_value is not None and not isinstance(args.exc_value, SystemExit):
                self.report(args.exc_value)
            before_thread(args)

        def on_main(kind, value, tb):
            if not isinstance(value, KeyboardInterrupt):
                self.report(value)
                self.write_spool()
            before_main(kind, value, tb)

        threading.excepthook, sys.excepthook = on_thread, on_main
        return self

    def write_spool(self):
        """Leaves what waits in the spool file for the next start (the process is ending)."""
        if not self.spool:
            return
        try:
            with self.cond:
                rows = list(self.waiting.values())
            if rows:
                with os.fdopen(os.open(self.spool, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf-8") as f:
                    json.dump(rows, f)
        except Exception:   # noqa: BLE001
            pass

    def _read_spool(self):
        if not self.spool or not os.path.exists(self.spool):
            return
        try:
            with open(self.spool, encoding="utf-8") as f:
                rows = json.loads(f.read(SPOOL_MAX))
        finally:
            os.unlink(self.spool)
        blank = {"fingerprint": "", "app": self.app, "kind": "", "message": "", "frames": "", "route": "", "count": 1,
                 "first_seen_ms": 0, "last_seen_ms": 0, "build": None, "trace_id": None}
        for row in rows[:MAX_WAITING]:
            if isinstance(row, dict) and row.get("fingerprint") and row.get("app") == self.app:
                self._add({k: row.get(k, v) for k, v in blank.items()})
