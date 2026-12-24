# manga-spherein-space

manga.spherein.space: a manga reader on top of the owner's AniList Reading list (MangaDex and Weeb Central as
sources). One Python file (`server.py`, standard library HTTP server) plus a single-page app in `web/index.html`.
Port 8799. Served from k3s (Deployment, 2 replicas) behind the spherein.space gateway; data in PostgreSQL
(database `manga`). Machine-specific facts (paths, secrets, tasks) are in the owner's private notes (SPHERE.md).

## Checks

- Tests: `"$LOCALAPPDATA/Programs/Python/Python313/python.exe" -m unittest discover -s tests` (Python is not on
  PATH). They use a temp data folder with `SPHERE_PG=off` and stub AniList and the alert webhook: keep it that way.
  New routes get a test of the guest / no-token case in `tests/test_server.py` (class `Routes`).
- The pre-push hook (`.githooks/pre-push`) byte-compiles every tracked `.py` file and runs the tests:
  `sh .githooks/pre-push`. Enable once per clone: `git config privacy-guard.localhooks .githooks`.
  `SPHERE_CHECKS=off git push` skips it.
- The page's rules for places, chapters and picks are the script `rules` in `web/index.html`, inline on purpose (a rolling
  update must not mix page and script versions): `node --test tests/rules.test.mjs`. What they mean and why:
  `docs/progress.md`; as examples: `tests/progress-vectors.json`. Change those first.
- Reader changes: `python tests/browser/reader.py` (phone, TV remote, offline, hanging connection; Playwright) and
  `bench.py` next to it for before and after figures. Not in the hook: they take minutes. The page's CSP blocks
  Playwright's `wait_for_function`: use `Device.wait`.
- Trying a change: a copy on a spare port with no database and no AniList writes:
  `SPHERE_PG=off MANGAVIEWER_DATA=./data "$LOCALAPPDATA/Programs/Python/Python313/python.exe" server.py --port 8800 --dry-run`.
  Never start anything on 8799 and never point a test copy at the live database.

## Deploy and roll back (pointers only)

- Deploy: `scripts/apply-manga.sh` in the k8s kit (`sphere-server/k8s`), run inside the cluster's WSL distro. It
  refuses a dirty tree: build a clean `git worktree` of the commit and pass `IMAGE=`, as the notes describe.
  `OWNERS_ONLY=1` after changing the owner ids (ConfigMap `manga-owners`).
- Roll back to the Windows copy: `scripts/cutover-manga.ps1 -Rollback` in the same kit (`scripts/install.ps1` here
  needs `-Force`, rollback only).
- `/livez` is the liveness probe (process only); `/healthz` is readiness and includes the database and `build`.
- Unhandled errors and 500s are recorded in the table `sphere_errors` (`ERRORS` in `server.py`; a new `/api` path goes
  in `ERROR_ROUTES`). Test: `SPHERE_TEST_DATABASE_URL=<throwaway db> python tests/errors_db.py`.

## Never

- Never edit `sphere_auth.py`, `sphere_errors.py`, `sphere_kit.py` or `web/tv.js`: they are generated from the gateway repo's
  `clients/` and checked for drift. Change them there and sync.
- `sphere_pg.py` is the same file in manga, west and anime: change one, copy it to the other two.
- `sphere_search.py` and `search_model.bin` (search by meaning) are the same files in manga and anime: change one, copy
  it to the other. Its tables need the database extension `vector`; the site must keep working without it, so they are
  never part of the migrations. Changing the model or how texts are made means a new `MODEL` name, then a
  `server.py --catalogue` run.
- AniList's terms forbid collecting its data: the search catalogue comes from MangaDex only.
- `requirements.txt` is hash-pinned; regenerate the hashes (see its header) instead of loosening a pin.
- Loopback POSTs need the `X-Manga-Token` local token; without it a request from this PC is a guest. Keep it that way,
  and keep refusing "this PC" when `Origin` is foreign or `Sec-Fetch-Site` is not same-origin/none.
- Guests (amr `guest`) get no AniList lists, no picks, no places, history, progress or scores, and the guest page
  rules: check `amr` on every new route.
- New chapter alerts stay off unless `MANGAVIEWER_ALERT_WEBHOOK` / `MANGAVIEWER_ALERT_FILE` holds a Discord webhook
  URL. Never put a real webhook in a test or a test copy, and never print it.
- `web/sw.js` is the service worker: a change there that renames a cache must keep the `manga-` prefix (old ones
  are deleted by that prefix).
- Whatever must reach the server (`/api/place`, `/api/read`, `/api/pick`) can arrive late, twice or out of order: go by
  when it happened (`event_time`), never by arrival.
- Blank-page check: inline scripts are allowed by CSP hash, computed the way browsers do (CRLF turned into LF).
  Never hash raw bytes; images built from a Windows tree carry CRLF. A `/csp-report` sample from one of the
  page's own scripts makes `/healthz` say `ok: false` with `problems` (table `page_reports`, key `blocked`).
- No second GitHub login: identity comes only from the gateway's v2 assertion (`expectHost` pinned).
- No personal data, machine paths or secret locations in the repo (a privacy guard checks every commit).

## Bugs and regressions
- Before fixing a bug, write a test that fails because of it, then fix it and watch the test pass. Keep the test.
- For a production incident, reproduce it locally from the live state (a copy of the data, never the live store) before changing code, and call it fixed only when that same reproduction is clean.
