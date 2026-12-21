"""sphere_pg.Db.migrate() waits for another copy that is migrating, past the role's lock_timeout (Review 09: the
app roles have lock_timeout 5 s). 500 ms on the connection stands in for the role's value, so no role is changed.

    SPHERE_PG_TEST_URL=postgresql://...  python scripts/test_sphere_pg_migrate.py

Only ever a throwaway database (the test makes and drops its own schema); skipped without SPHERE_PG_TEST_URL.
sphere_pg.py is the same file in manga, west and AnimeViewer, so this covers all three."""
import os
import sys
import threading
import time
import unittest
from pathlib import Path
from urllib.parse import quote

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import sphere_pg  # noqa: E402

URL = os.environ.get("SPHERE_PG_TEST_URL", "")


@unittest.skipUnless(URL and sphere_pg.psycopg, "SPHERE_PG_TEST_URL not set (or psycopg missing)")
class MigrateWaits(unittest.TestCase):
    def test_second_copy_waits_for_the_first(self):
        schema = f"sphere_pg_test_{os.getpid()}"
        sep = "&" if "?" in URL else "?"
        url = f"{URL}{sep}options={quote(f'-c search_path={schema} -c lock_timeout=500')}"
        with sphere_pg.psycopg.connect(URL, autocommit=True) as admin:
            admin.execute(f'create schema if not exists "{schema}"')
        db = sphere_pg.Db.__new__(sphere_pg.Db)   # no pool or background threads: migrate() only
        db.app, db.direct_url, db.log = "test", url, lambda *_: None
        db.lock_id = 424242
        db.migrations = ["create table t (k text primary key)"]
        holder = sphere_pg.psycopg.connect(URL, autocommit=True)
        try:
            holder.execute("select pg_advisory_lock(%s)", (db.lock_id,))
            threading.Timer(1.5, lambda: holder.execute("select pg_advisory_unlock(%s)", (db.lock_id,))).start()
            t0 = time.time()
            db.migrate()
            self.assertGreaterEqual(time.time() - t0, 1.2, "it waited for the other copy")
            with sphere_pg.psycopg.connect(url) as c:
                self.assertEqual(c.execute("select count(*) from schema_migrations").fetchone()[0], 1)
        finally:
            time.sleep(0.2)
            holder.close()
            with sphere_pg.psycopg.connect(URL, autocommit=True) as admin:
                admin.execute(f'drop schema if exists "{schema}" cascade')


if __name__ == "__main__":
    unittest.main()
