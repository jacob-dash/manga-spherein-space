"""PostgreSQL storage for the small spherein.space Python sites (manga, west, anime).

One copy per site, identical in each repo (manga-spherein-space, west-spherein-space, AnimeViewer): change one,
copy it to the others. The sites keep small key -> JSON-document maps (match caches, watch progress, settings);
each map is one table here:

    <table>(key text primary key, value jsonb not null, updated_at timestamptz not null default now())

Where the connection string comes from, first found wins (SPHERE_PG=off: none, the old JSON files):
  1. DATABASE_POOL_URL / DATABASE_URL in the environment (pods: secret pg-<app>);
  2. the env file named by SPHERE_PG_ENV, or Infrastructure/data/sphere-k8s/secrets/<app>.env next to the repo
     (Windows: host localhost through hostlink).
Runtime queries go through the pooler (transaction mode: no session state, prepare_threshold=None, only
transaction-scoped advisory locks). Migrations run once at start on the direct URL under pg_advisory_lock.

With no database configured at all the store falls back to the old JSON file in the data folder (development and
tests). Once a site's files were imported (renamed *.before-postgres.json) it refuses that fallback: it never starts
empty in silence. When the database can't be reached, every call raises the site's 503 error and health() is false;
the pool keeps retrying in the background.
"""
from __future__ import annotations

import atexit
import copy
import json
import os
import threading
import time
import zlib
from pathlib import Path

try:   # only needed when a database is configured
    import psycopg
    from psycopg.types.json import Jsonb
    from psycopg_pool import ConnectionPool
except ImportError:   # pragma: no cover - reported by Db.problem
    psycopg = None

LEGACY_SUFFIX = ".before-postgres"


def _env_file(path):
    found = {}
    try:
        for line in Path(path).read_text("utf-8-sig").splitlines():
            name, sep, value = line.strip().partition("=")
            if sep and name and not name.startswith("#"):
                found[name.strip()] = value.strip().strip('"').strip("'")
    except OSError:
        pass
    return found


def connection_urls(app, root):
    """(pool url, direct url) or (None, None) when no database is configured (or SPHERE_PG=off: the JSON files,
    for a rollback; rename the *.before-postgres.json files back first)."""
    if os.environ.get("SPHERE_PG", "").lower() == "off":
        return None, None
    pool, direct = os.environ.get("DATABASE_POOL_URL"), os.environ.get("DATABASE_URL")
    if not (pool or direct):
        given = os.environ.get("SPHERE_PG_ENV")
        file = Path(given) if given else Path(root).resolve().parent / "data" / "sphere-k8s" / "secrets" / f"{app}.env"
        env = _env_file(file)
        pool, direct = env.get("DATABASE_POOL_URL"), env.get("DATABASE_URL")
    if not (pool or direct):
        return None, None
    return pool or direct, direct or pool


class Db:
    """The site's database: a small pool, migrations applied at start, health."""

    def __init__(self, app, root, migrations, error, log=print, state=None):
        """`migrations`: SQL strings, the n-th is version n+1 (append only). `error(text)` makes the exception the
        site turns into a 503. `state` is the data folder (for the JSON fallback)."""
        self.app, self.migrations, self.error, self.log, self.state = app, list(migrations), error, log, state
        self.lock_id = zlib.crc32(f"sphere-app:{app}".encode())   # the app's advisory lock constant
        self.pool_url, self.direct_url = connection_urls(app, root)
        self.ready = threading.Event()
        self.problem = ""
        self.pool = None
        self._checked = (0.0, False)
        if not self.pool_url:
            return
        if psycopg is None:
            self.problem = "psycopg is not installed"
            return
        self.pool = ConnectionPool(self.pool_url, min_size=1, max_size=int(os.environ.get("SPHERE_PG_POOL") or 4),
                                   kwargs={"prepare_threshold": None, "autocommit": False, "connect_timeout": 5},
                                   open=False, timeout=5, check=ConnectionPool.check_connection, name=f"{app}-pg")
        self.pool.open(wait=False)
        atexit.register(self.close)
        threading.Thread(target=self._migrate_loop, name=f"{app}-migrate", daemon=True).start()
        threading.Thread(target=self._health_loop, name=f"{app}-health", daemon=True).start()

    def close(self):
        if self.pool:
            self.pool.close(timeout=2)

    @property
    def enabled(self):
        return bool(self.pool_url)

    # ---- migrations ----
    def _migrate_loop(self):
        delay = 1
        while True:
            try:
                self.migrate()
                self.ready.set()
                self.problem = ""
                return
            except Exception as e:   # noqa: BLE001 - logged, retried
                self.problem = f"{type(e).__name__}: {str(e)[:160]}"
                self.log(f"[db] not ready ({self.problem}); retrying in {delay} s")
                time.sleep(delay)
                delay = min(delay * 2, 30)

    def migrate(self):
        """Applies the migrations not yet recorded, under the app's session advisory lock (direct connection)."""
        with psycopg.connect(self.direct_url, autocommit=True, connect_timeout=5) as c:
            # The role's lock_timeout (5 s) and statement_timeout (15 s) would end the wait for another copy that is
            # migrating, or a long migration. This connection is used for nothing else and closed after.
            c.execute("set lock_timeout = '120s'")
            c.execute("set statement_timeout = 0")
            c.execute("select pg_advisory_lock(%s)", (self.lock_id,))
            try:
                c.execute("create table if not exists schema_migrations "
                          "(version integer primary key, applied_at timestamptz not null default now())")
                done = {r[0] for r in c.execute("select version from schema_migrations")}
                for n, sql in enumerate(self.migrations, 1):
                    if n in done:
                        continue
                    with c.transaction():
                        c.execute(sql)
                        c.execute("insert into schema_migrations (version) values (%s)", (n,))
                    self.log(f"[db] applied migration {n}")
            finally:
                c.execute("select pg_advisory_unlock(%s)", (self.lock_id,))

    # ---- use ----
    def conn(self):
        """A pooled connection in a transaction (commits on success), or the site's 503 error."""
        if not self.pool:
            raise self.error("The database is not configured" + (f" ({self.problem})." if self.problem else "."))
        if not self.ready.wait(timeout=5):
            raise self.error("The database is not ready yet. Try again in a moment.")
        return _Checkout(self)

    def health(self):
        """True when the database answered its last check (made every 5 s off the request path, every second
        while it fails). Always true for the JSON fallback unless an imported file is missing its database."""
        if not self.enabled:
            return not self.problem
        return self._checked[1]

    def _health_loop(self):
        while True:
            ok = False
            if self.ready.is_set():
                try:
                    with self.pool.connection(timeout=3) as c:
                        c.execute("select 1")
                    ok = True
                except Exception:   # noqa: BLE001
                    ok = False
            self._checked = (time.monotonic(), ok)
            time.sleep(5 if ok else 1)


class _Checkout:
    def __init__(self, db):
        self.db, self.cm = db, None

    def __enter__(self):
        try:
            self.cm = self.db.pool.connection(timeout=5)
            return self.cm.__enter__()
        except Exception as e:   # noqa: BLE001 - pool timeout or connection failure
            self.cm = None
            raise self.db.error("The database can't be reached. Try again in a moment.") from e

    def __exit__(self, kind, value, tb):
        if self.cm is None:
            return False
        try:
            return self.cm.__exit__(kind, value, tb)
        except Exception as e:   # noqa: BLE001 - a commit that failed
            if kind is None:
                raise self.db.error("The database can't be reached. Try again in a moment.") from e
            return False


def kv_table_sql(table):
    return (f"create table if not exists {table} (key text primary key, value jsonb not null, "
            f"updated_at timestamptz not null default now())")


class KV:
    """A key -> JSON document map in one table (or, with no database configured, in a JSON file).

    get / get_many / all read; update merges fields into one document; put / put_many / delete write; change(fn)
    hands fn the whole map to change in place (the old JsonStore pattern) and writes back only what changed, under a
    transaction-scoped advisory lock so two instances never interleave."""

    def __init__(self, db, table, legacy_name=None):
        self.db, self.table, self.legacy_name = db, table, legacy_name
        self.key_lock = zlib.crc32(f"{db.app}:{table}".encode()) & 0x7FFFFFFF
        self.lock = threading.Lock()
        self.file = (Path(db.state) / legacy_name) if (db.state and legacy_name) else None
        self.data = None
        if not db.enabled and self.file is not None:
            imported = self.file.with_name(self.file.stem + LEGACY_SUFFIX + self.file.suffix)
            if imported.exists() and not self.file.exists():
                db.problem = f"{legacy_name} was moved to PostgreSQL but no database is configured"
                db.log(f"[db] {db.problem}: refusing to start empty")
            else:
                self.data = _load(self.file)

    # ---- JSON fallback ----
    def _file_mode(self):
        if self.db.enabled:
            return False
        if self.data is None:
            raise self.db.error(f"Storage is not available ({self.db.problem or 'no database'}).")
        return True

    def _save(self):
        tmp = self.file.with_name(f"{self.file.name}.{os.getpid()}.tmp")
        tmp.write_text(json.dumps(self.data, separators=(",", ":")), "utf-8")
        for attempt in range(20):
            try:
                os.replace(tmp, self.file)
                return
            except PermissionError:
                time.sleep(0.05 * (attempt + 1))
        os.replace(tmp, self.file)

    # ---- reads ----
    def get(self, key, default=None):
        if self._file_mode():
            return copy.deepcopy(self.data.get(key, default))
        with self.db.conn() as c:
            row = c.execute(f"select value from {self.table} where key = %s", (str(key),)).fetchone()
        return row[0] if row else default

    def get_many(self, keys):
        keys = [str(k) for k in keys]
        if self._file_mode():
            return {k: copy.deepcopy(self.data[k]) for k in keys if k in self.data}
        if not keys:
            return {}
        with self.db.conn() as c:
            return dict(c.execute(f"select key, value from {self.table} where key = any(%s)", (keys,)).fetchall())

    def all(self):
        if self._file_mode():
            return copy.deepcopy(self.data)
        with self.db.conn() as c:
            return dict(c.execute(f"select key, value from {self.table}").fetchall())

    snapshot = all

    # ---- writes ----
    def update(self, key, **values):
        """Merges `values` into the document at `key` (made when missing); returns the new document."""
        key = str(key)
        if self._file_mode():
            with self.lock:
                entry = dict(self.data.get(key) or {})
                entry.update(values)
                self.data[key] = entry
                self._save()
                return copy.deepcopy(entry)
        with self.db.conn() as c:
            row = c.execute(
                f"insert into {self.table} (key, value) values (%s, %s) on conflict (key) do update "
                f"set value = {self.table}.value || excluded.value, updated_at = now() returning value",
                (key, Jsonb(values))).fetchone()
        return row[0]

    def put(self, key, value):
        self.put_many({key: value})

    def put_many(self, items):
        if not items:
            return
        if self._file_mode():
            with self.lock:
                self.data.update({str(k): copy.deepcopy(v) for k, v in items.items()})
                self._save()
            return
        with self.db.conn() as c:
            with c.cursor() as cur:
                cur.executemany(
                    f"insert into {self.table} (key, value) values (%s, %s) on conflict (key) do update "
                    f"set value = excluded.value, updated_at = now()",
                    [(str(k), Jsonb(v)) for k, v in items.items()])

    def delete(self, key):
        if self._file_mode():
            with self.lock:
                if self.data.pop(str(key), None) is not None:
                    self._save()
            return
        with self.db.conn() as c:
            c.execute(f"delete from {self.table} where key = %s", (str(key),))

    def change_one(self, key, fn):
        """fn(doc) changes one document in place (an empty dict when there is none) and returns a result; the
        document is written only when it changed (a missing one only when fn put something in it). Reads and locks
        that one row (select ... for update), so saves of different keys never wait on each other; use it instead of
        change() whenever one key is enough. Concurrent first writes of the same new key: the last one wins."""
        key = str(key)
        if self._file_mode():
            with self.lock:
                before = self.data.get(key)
                doc = copy.deepcopy(before) if isinstance(before, dict) else {}
                result = fn(doc)
                if (before is not None and doc != before) or (before is None and doc):
                    self.data[key] = doc
                    self._save()
                return copy.deepcopy(result)
        with self.db.conn() as c:
            # Shared: any number of change_one at once, but never beside a whole-map change() (which takes it exclusive).
            c.execute("select pg_advisory_xact_lock_shared(%s, %s)", (self.db.lock_id & 0x7FFFFFFF, self.key_lock))
            row = c.execute(f"select value from {self.table} where key = %s for update", (key,)).fetchone()
            before = row[0] if row else None
            doc = copy.deepcopy(before) if isinstance(before, dict) else {}
            result = fn(doc)
            if (before is not None and doc != before) or (before is None and doc):
                c.execute(f"insert into {self.table} (key, value) values (%s, %s) on conflict (key) do update "
                          f"set value = excluded.value, updated_at = now()", (key, Jsonb(doc)))
            return copy.deepcopy(result)

    def change(self, fn):
        """fn(map) changes the whole map in place and returns a result; only changed documents are written. Reads the
        whole table: prefer change_one() when only one key changes."""
        if self._file_mode():
            with self.lock:
                result = fn(self.data)
                self._save()
                return result
        with self.lock, self.db.conn() as c:
            c.execute("select pg_advisory_xact_lock(%s, %s)", (self.db.lock_id & 0x7FFFFFFF, self.key_lock))
            before = dict(c.execute(f"select key, value from {self.table}").fetchall())
            data = copy.deepcopy(before)
            result = fn(data)
            changed = [(k, Jsonb(v)) for k, v in data.items() if before.get(k) != v]
            gone = [k for k in before if k not in data]
            with c.cursor() as cur:
                if changed:
                    cur.executemany(
                        f"insert into {self.table} (key, value) values (%s, %s) on conflict (key) do update "
                        f"set value = excluded.value, updated_at = now()", changed)
                if gone:
                    cur.execute(f"delete from {self.table} where key = any(%s)", (gone,))
            return copy.deepcopy(result)


def _load(file):
    try:
        data = json.loads(file.read_bytes().decode("utf-8-sig"))
        return data if isinstance(data, dict) else {}
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        bad = file.with_name(f"{file.name}.bad-{time.strftime('%Y%m%d-%H%M%S')}")
        try:
            file.replace(bad)
        except OSError:
            pass
        return {}


def import_legacy(db, stores, folder, log=print, transform=None):
    """One-shot import of the old JSON files in `folder` into their tables; idempotent.

    `stores`: {file name: KV}. A file's documents are upserted, except where the row was changed after the file was
    last written (the database is then the newer copy: a copy of the site already ran on PostgreSQL). Every
    document is read back and checked, and only then is the file renamed <name>.before-postgres.json. A file already
    renamed is skipped. `transform(name, data)` may reshape a file's dict first. Returns
    {file name: {"written": n, "newer_in_db": n} | "skipped" | "missing"}."""
    if not db.enabled:
        raise SystemExit("no database configured (DATABASE_URL or the secrets env file)")
    if not db.ready.wait(timeout=60):
        raise SystemExit(f"database not ready: {db.problem}")
    folder, report = Path(folder), {}
    for name, kv in stores.items():
        file = folder / name
        done = file.with_name(file.stem + LEGACY_SUFFIX + file.suffix)
        if not file.exists():
            report[name] = "skipped" if done.exists() else "missing"
            continue
        written_at = file.stat().st_mtime
        raw = json.loads(file.read_bytes().decode("utf-8-sig"))
        if not isinstance(raw, dict):
            raise SystemExit(f"{name}: not a JSON object, left in place")
        data = {str(k): v for k, v in (transform(name, raw) if transform else raw).items()}
        t = kv.table
        with db.conn() as c:
            with c.cursor() as cur:
                cur.executemany(
                    f"insert into {t} (key, value) values (%s, %s) on conflict (key) do update "
                    f"set value = excluded.value, updated_at = now() "
                    f"where {t}.value is distinct from excluded.value and {t}.updated_at < to_timestamp(%s)",
                    [(k, Jsonb(v), written_at) for k, v in data.items()])
            back = {r[0]: (r[1], r[2]) for r in c.execute(
                f"select key, value, extract(epoch from updated_at) from {t} where key = any(%s)", (list(data),))}
        newer = 0
        for k, v in data.items():
            got = back.get(k)
            if got is None:
                raise SystemExit(f"{name}: {k} is missing after the import; file left in place")
            if got[0] != json.loads(json.dumps(v)):
                if float(got[1]) > written_at:
                    newer += 1   # changed in the database after the file: kept
                else:
                    raise SystemExit(f"{name}: {k} reads back differently; file left in place")
        file.replace(done)
        report[name] = {"written": len(data) - newer, "newer_in_db": newer}
        log(f"[import] {name}: {len(data)} documents ({newer} newer in the database kept), file kept as {done.name}")
    return report
