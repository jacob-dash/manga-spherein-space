<p align="center">
  <img src="web/icon.svg" width="72" height="72" alt="">
</p>

<h1 align="center">manga.spherein.space</h1>

<p align="center">
  A manga tracker and reader for a phone browser: AniList for titles and lists, MangaDex and Weeb Central for chapters.
</p>

<p align="center">
  <img alt="Python 3.10+" src="https://img.shields.io/badge/python-3.10%2B-3776AB?logo=python&logoColor=white">
  <img alt="PostgreSQL" src="https://img.shields.io/badge/storage-PostgreSQL-4169E1?logo=postgresql&logoColor=white">
  <img alt="Docker image" src="https://img.shields.io/badge/container-Docker-2496ED?logo=docker&logoColor=white">
  <img alt="No frontend build" src="https://img.shields.io/badge/frontend-single%20HTML%20file-555">
</p>

MangaViewer is one small Python server (standard library HTTP server, no framework) and one HTML page. AniList
supplies the titles, covers, search and your reading lists. The chapters come from **MangaDex** or **Weeb Central**,
both matched to the AniList entry by id. The browser loads the page images straight from those sources; the server
only relays an image when a direct load fails. Reaching the last page of a chapter moves your AniList progress up.

It is built to run behind the sphere-auth gateway (an SSO reverse proxy that signs people in once and vouches for
them in a signed header), so it has no sign-in of its own.

## Contents

- [Features](#features)
- [How it works](#how-it-works)
- [Sources](#sources)
- [Requirements](#requirements)
- [Quick start](#quick-start)
- [Configuration](#configuration)
- [API](#api)
- [Access model](#access-model)
- [Security notes](#security-notes)
- [Development](#development)
- [Deployment](#deployment)
- [Project layout](#project-layout)
- [Troubleshooting](#troubleshooting)
- [Credits](#credits)

## Features

**Home**
- **Continue reading** merges your places on this device with the AniList **Reading** list (Rereading counts too)
  and shows "N new" once the latest chapter is known.
- **New chapters** (MangaDex's newest English chapters, one per title that links to AniList), **Trending** and
  **Popular manhwa**.

**Finding titles**
- **Browse**: AniList trending, popular, top rated and new, filtered by manga, manhwa or manhua, with paging.
- **Search**: AniList search. Light novels and adult titles are left out everywhere.
- **Title page** (`/manga/<AniList id>`): details, authors, related titles and recommendations, plus the chapter list
  with a MangaDex / Weeb Central switch. Chapters already read are marked, from AniList progress and from this
  device. The main button says Start reading, Continue (with the page) or Read with the next chapter number.

**Reader** (`/manga/<id>/<md|wc>/<chapter>?p=N`)
- **Pages** mode: tap the sides, use the arrow keys or swipe. Left to right or right to left. Fit the whole page or
  the width.
- **Long strip** mode, the default for manhwa and manhua, as a column or full width.
- A page grid (thumbnail wall), a page slider, and previous / next chapter.
- The next pages and the next chapter's pages load ahead. Your page in each chapter is remembered, and for the owner
  it follows you between devices (a phone and a TV continue from the same page), also after reading offline. So does a
  source match picked by hand.
- **Other source when needed**: when the chosen source has nothing past the chapter you finished, or skips numbers the
  other source has, Next (and the title page's main button) goes to the other source's next chapter.
- **Offline**: the download button on a title page saves the next three chapters on the device (a service worker,
  `web/sw.js`, keeps the pages, the chapter list and the page images); saved chapters open with no connection. The
  button removes them again once everything is saved, and **My list > Places** can remove all of them.
- MangaDex image quality: original or data saver. Tapping the middle hides the bars.
- Keys: Left / Right (or `A` / `D`), Space / PgDn and PgUp, Home / End, `[` and `]` for chapters, `G` for the grid,
  Esc to close a sheet or leave the reader.

**Progress and lists**
- Reaching the last page of a chapter moves AniList progress up to that chapter (`POST /api/read`). It never moves
  progress down. Planned, paused or dropped titles become Reading, and reaching the last chapter of a finished title
  marks it Completed. `--dry-run` logs the change instead of sending it.
- **Mark read up to a chapter**: the check-list button on a title page, then tap a chapter: AniList progress is set
  to it, down as well as up (`POST /api/progress`). Every progress change, automatic or by hand, shows an **Undo**.
- **Scores**: your own AniList score from the title page (0 to 10 in halves), and 1 to 10 buttons at the end of the
  last chapter of a title that became Completed (`POST /api/score`).
- **My list** (`/library?s=reading|planning|completed|paused|dropped|here|history`): your AniList manga lists, your
  reading places (`here`), and the **History** of chapters you finished with counts for the last week and month. Every
  list can be filtered by title and sorted by recent, title or score.
- **New chapter alerts** (off unless configured): a Discord webhook gets one plain message when a title on the Reading
  list gets a chapter past both your progress and the last one announced. See `MANGAVIEWER_ALERT_WEBHOOK`.

**TV and install**
- TV mode through the shared `web/tv.js` (on automatically in TV browsers; `?tv=1` / `?tv=0` forces it for one page
  load) and `html.tv` styles. In the reader, Left / Right turn pages, Up at the top of a long strip reaches the bar,
  and Back closes the sheets before leaving the reader.
- A web app manifest, so the site can be added to a phone's home screen.

## How it works

```mermaid
flowchart LR
    B["Phone or TV browser"] -->|HTTPS| G["SSO gateway<br/>(sphere-auth)"]
    G -->|"X-Sphere-Auth (v2, Ed25519)"| S["MangaViewer<br/>server.py :8799"]
    S --> AL["AniList GraphQL"]
    S --> MD["MangaDex API"]
    S --> WC["Weeb Central"]
    S --> PG[("PostgreSQL<br/>sources, image_hosts")]
    B -. "page images, direct" .-> MDH["MangaDex@Home"]
    B -. "page images, direct" .-> WCI["Weeb Central image hosts"]
    B -. "fallback: /img relay" .-> S
```

1. The browser asks the gateway for a page; the gateway signs the visitor in and adds a short-lived `X-Sphere-Auth`
   assertion. The server checks the signature, the host it was issued for and the account id.
2. The server queries AniList for titles and lists, and matches each AniList id to a MangaDex manga and a Weeb Central
   series. Matches are kept in PostgreSQL so every replica shares them.
3. For a chapter, the server returns the page image URLs. The browser loads the images itself; only a failed image is
   fetched again through `/img`.
4. When you finish a chapter, the page posts to `/api/read` and the server updates AniList with the connected
   account's token, which never reaches the browser.

Background work: the titles on your Reading list (up to 40) are looked up one at a time every 6 hours, so Home can
show which ones have new chapters without anyone opening them first.

## Sources

| | MangaDex | Weeb Central |
|---|---|---|
| Matching | `links.al` on MangaDex's manga record (exact), else an exact title | the series page links `anilist.co/manga/<id>` (exact), else an exact title |
| Chapters | the English chapters MangaDex itself hosts (`includeExternalUrl=0`), one per chapter number, preferring the group with the most chapters | the full chapter list |
| Pages | `/at-home/server/<chapter>`: the browser loads them from `*.mangadex.network` directly (CORS is open) | the browser loads them directly from its image hosts (no Referer needed) |
| Good for | fan translations, manhwa and manhua | licensed titles that MangaDex has removed |
| Pace | 4 requests a second | 3 requests a second |

- Matches are stored in PostgreSQL (table `sources`) and kept 14 days. The source with the higher chapter number is
  the default, and the choice is remembered per title.
- If a source finds no exact match, the page lists its candidates so you can pick the right one (owner only). A picked
  title must not link to another AniList entry, and MangaDex titles rated pornographic are never read.
- A MangaDex@Home server that went away gets a fresh one.
- AniList is paced at about one request a second. A request that would wait more than about 8 to 10 seconds for its
  turn gets a 503 at once instead of queuing.
- Not-found answers are kept 5 minutes and source failures 20 seconds, so repeated requests don't hit the source again.
  At most 4 titles are looked up at the sources at once, and guests (and the background warm-up) get at most 2 of them.

## Requirements

- Python 3.10 or newer (the container image uses 3.13).
- The packages in [`requirements.txt`](requirements.txt), pinned with hashes: `cryptography` (the gateway assertion
  check), `psycopg[binary]` and `psycopg-pool` (PostgreSQL).
- PostgreSQL for shared storage. Without one, the server can keep its match cache in a JSON file instead (see
  [Quick start](#quick-start)).
- For AniList features: an AniList access token in a JSON file (see `MANGAVIEWER_ANILIST_FILE`), and the sphere-auth
  gateway in front so the owner can be recognised.

## Quick start

```sh
pip install --require-hashes -r requirements.txt

# With PostgreSQL
DATABASE_URL=postgresql://manga:secret@localhost:5432/manga python server.py
# -> http://127.0.0.1:8799

# Without a database: a JSON file in an empty data folder
SPHERE_PG=off MANGAVIEWER_DATA=./data python server.py --port 8800

# A test copy that never changes AniList
python server.py --port 8800 --dry-run
```

> [!NOTE]
> A browser on the same machine (`http://127.0.0.1:<port>`) counts as a guest: it can browse and read, but sees no
> AniList account and cannot change progress. Owner access comes through the gateway, or from a program that sends
> the `X-Manga-Token` header. See [Access model](#access-model).

### Command-line options

| Option | Default | Meaning |
|---|---|---|
| `--port N` | `8799` (`MANGAVIEWER_PORT`) | port to listen on |
| `--bind ADDR` | `127.0.0.1` (`MANGAVIEWER_BIND`) | address to listen on (`0.0.0.0` in a container) |
| `--hostname NAME` | `manga.spherein.space` (`MANGAVIEWER_HOSTNAME`) | the public name the site is served under; assertions must be issued for it |
| `--dry-run` | off (`MANGAVIEWER_DRY_RUN=1`) | log AniList progress changes instead of sending them |
| `--import-legacy DIR` | | import an old `sources.json` from `DIR` into PostgreSQL (idempotent), then exit |

## Configuration

Everything is set by environment variables; the command-line options above override their own variables.

| Variable | Default | Meaning |
|---|---|---|
| `MANGAVIEWER_DATA` | `%LOCALAPPDATA%\MangaViewer` on Windows, else `MangaViewer/` in the repo | data folder: `local-token.txt`, `server.log`, and `sources.json` when no database is used |
| `MANGAVIEWER_LOCAL_TOKEN_FILE` | `<data>/local-token.txt` | the token for `X-Manga-Token`; made once (64 hex characters, readable only by the current account) when missing |
| `MANGAVIEWER_ANILIST_FILE` | a file in a companion app's data folder | the AniList account as JSON: `{"accessToken": "...", "user": {"id": N}, "expiresAt": "ISO time"}` (`expiresAt` optional). On Windows the file may instead hold `{"dpapi": "<base64>"}`, sealed with DPAPI for the same user. Re-read when it changes |
| `SPHERE_AUTH_PUBLIC_KEY_FILE` | a per-user file in the Windows local app data folder | the gateway's Ed25519 public key. Without a key file nobody is signed in |
| `SPHERE_AUTH_DIR` | a sibling `auth-spherein-space` folder | folder holding the gateway's `sphere.config.json`; only its `allowedGithubIds` list is read (re-read on change, no restart) |
| `DATABASE_POOL_URL` | | PostgreSQL URL used for queries (a PgBouncer pooler in transaction mode works: no prepared statements, no session state) |
| `DATABASE_URL` | | direct PostgreSQL URL, used for migrations; either URL alone is enough |
| `SPHERE_PG_ENV` | | an env file to read `DATABASE_POOL_URL` / `DATABASE_URL` from when they are not in the environment |
| `SPHERE_PG` | | `off` = no database; use the JSON file in the data folder |
| `SPHERE_PG_POOL` | `4` | largest number of pooled connections |
| `SPHERE_LOG_STDOUT` | | set it to keep the log on stdout (containers). Otherwise, with no console attached, output goes to `<data>/server.log`, moved to `server.log.1` past 2 MB |
| `MANGAVIEWER_ALERT_WEBHOOK` | | a Discord webhook URL (`https://discord.com/api/webhooks/<id>/<token>`) for new chapter alerts; anything else leaves alerts off. Keep it in a secret |
| `MANGAVIEWER_ALERT_FILE` | | a file holding that URL instead (a mounted secret) |

### Search by meaning

The search box also finds titles by what they are about, and "More like this" goes on with the titles nearest in
meaning after AniList's recommendations. `server.py --catalogue` (a weekly job; it resumes) reads MangaDex's ten thousand
most followed safe and suggestive titles that link to AniList into table `catalog` and makes their vectors
(`sphere_search.py`: static word vectors from [potion-base-8M](https://huggingface.co/minishlab/potion-base-8M), MIT, in
`search_model.bin`, plus BM25), kept in `search_vectors` with the model's name and dimension. It needs the PostgreSQL
extension `vector`; without it, or without a database, the site searches AniList by title only, as before. The cards of
what was found come from AniList under the usual filters (no adult titles, no novels).

### Storage

PostgreSQL holds key / JSON-document tables, created by the server's migrations at start (under an advisory lock,
recorded in `schema_migrations`):

| Table | Key | Value |
|---|---|---|
| `sources` | AniList id | the MangaDex and Weeb Central matches, when they were made, a hand pick, and the latest chapter seen |
| `image_hosts` | host name | when a Weeb Central chapter last pointed at it (`/img` only fetches from hosts seen in the last 30 days) |
| `page_reports` | `blocked` | the last report of this page's own script being blocked (see `/healthz`) |
| `places` | AniList id | the owner's place in a title (source, chapter, page, chapters finished, the page's `updated` time); a removed one leaves `{dropped: true}`; key `_cleared` holds when all were cleared |
| `history` | `log` | `{"items": [...]}`: the last 2000 chapters finished (title, chapter, source, unix time) |
| `alerts` | AniList id | `{"n": <last chapter announced>}` (the row lock keeps two pods from announcing it twice) |

If the database can't be reached, `/healthz` answers 503 and requests that need it answer 503; the pool keeps
retrying in the background. If `sources.json` was already imported (renamed `sources.before-postgres.json`) and no
database is configured, the server refuses to fall back to an empty file.

## API

All answers are JSON unless noted. "Session" means a valid gateway assertion, or a request made on the machine itself
(see [Access model](#access-model)). Without a session, HTML requests are redirected to `/login` and others get
`401 {"error": "Sign in first"}`.

<details>
<summary><b>Routes</b></summary>

| Method | Path | Auth | Purpose |
|---|---|---|---|
| GET | `/livez` | none | `{"ok": true}` while the process answers; never looks at the database |
| GET | `/healthz` | none | `{"ok": true}`, or 503 `{"ok": false, "error": "database unavailable"}` |
| GET | `/login` | none | signed in: redirect to `?next=`; else a page that links to the gateway's `/.sphere/login` (401) |
| GET | `/manifest.json`, `/icon.svg`, `/tv.js` | none | static files |
| GET | `/`, `/search`, `/browse`, `/library`, `/manga/<id>`, `/manga/<id>/<md\|wc>/<chapter>` | session | the app page (`web/index.html`) |
| GET | `/api/me` | session | `{local, guest, dry}` |
| GET | `/api/reading[?refresh=1]` | owner | the AniList Reading list with the latest chapter per title; guests get `{"connected": false}` |
| GET | `/api/lists[?refresh=1]` | owner | every AniList manga list by status; guests get empty lists |
| GET | `/api/find?q=` | session | AniList search (2 to 100 characters) |
| GET | `/api/browse?sort=&country=&page=` | session | `sort` = `trending`, `popular`, `top`, `new`; `country` = `JP`, `KR`, `CN` or empty; `page` 1 to 50 |
| GET | `/api/updates` | session | MangaDex's newest chapters, with AniList covers |
| GET | `/api/info?id=` | session | one AniList title with authors, related titles and recommendations |
| GET | `/api/chapters?id=[&md=][&wc=][&refresh=1]` | session | both sources' matches, candidates and chapter lists. `md` (UUID) and `wc` (ULID) pick a source title and `refresh` looks again: owner only |
| GET | `/api/pages?src=md\|wc&cid=&id=[&saver=1]` | session | page and thumbnail URLs for one chapter. Guests must give the title `id`, and the chapter must be in that title's list |
| GET | `/img?u=<url>` | session | relays one page image from an allowed host (see [Security notes](#security-notes)) |
| GET | `/sw.js` | session | the service worker, with its own CSP (`connect-src 'self' https:` to save page images) |
| GET | `/api/places` | owner | `{places: {<id>: entry}, cleared, picks, now}`; guests get none |
| GET | `/api/history` | owner | `{items, stats: {week, month, year, total, titlesMonth, daysMonth}}`; guests get none |
| POST | `/api/read` | owner | body `{"id": <AniList id>, "ch": <chapter>[, "at", "clock"]}`: moves AniList progress up (`at` = when it was finished, `clock` = the device's time now, for one reported late); returns `{progress, status, changed, was, wasStatus}` |
| POST | `/api/progress` | owner | body `{"id", "ch"[, "status"]}`: sets progress to exactly `ch` (down too); `status` puts an old status back (undo) |
| POST | `/api/pick` | owner | a title's hand-picked MangaDex / Weeb Central match and preferred source; the last choice per field wins |
| POST | `/api/score` | owner | body `{"id", "score"}`: 0 to 10 in steps of 0.5 (0 clears); the title must be on a list |
| POST | `/api/place` | owner | body: one place entry (merged: the newer `updated` wins, finished chapters are joined), or `{"id", "drop": true}`. Up to 256 KB. The rules are in [docs/progress.md](docs/progress.md) |
| POST | `/api/places/clear` | owner | clears every place (not the history) |

</details>

POST bodies are JSON, at most 4096 bytes (256 KB for `/api/place`). A POST whose `Origin` is not this site's host is
refused with 403.

## Access model

| Who | How they are recognised | What they can do |
|---|---|---|
| **Owner** | a v2 `X-Sphere-Auth` assertion for this site's hostname, signed by the gateway, whose account id is in `allowedGithubIds` | everything: AniList lists, progress, source picks, refreshes |
| **Guest** (guest link or named member at the gateway) | the same assertion with `"guest"` in `amr` | browse and read the chapters of titles the site lists. AniList shows as not connected; no progress changes, no source picks, no forced refresh; at most 2 of the 4 lookup slots |
| **This machine, with token** | loopback peer, `Host: 127.0.0.1:<port>` or `localhost:<port>`, none of the headers a tunnel or the gateway add (`Cf-Connecting-IP`, `Cf-Ray`, `Cf-Visitor`, `X-Forwarded-For`, `X-Forwarded-Host`, `X-Sphere-Auth`), and `X-Manga-Token: <token>` | owner rights. In a container, a `kubectl port-forward` arrives on the pod's loopback and counts the same way |
| **This machine, without token** | as above, without the header | guest rights |
| Anyone else | | `/livez`, `/healthz`, `/login` and the static files only |

A browser page on another site can't borrow the local route: a foreign `Origin`, or `Sec-Fetch-Site` other than
`same-origin` / `none`, makes the request not local. Any POST made on the machine needs the token, even from the
owner. The site has no sign-in of its own; `/login` only points at the gateway.

## Security notes

- **Assertions** are checked with the vendored verifier [`sphere_auth.py`](sphere_auth.py): Ed25519 signature, the
  `host` pinned to `--hostname` (never the request's `Host`), and a short lifetime (the gateway issues each one for
  60 seconds; the verifier accepts at most 120). An assertion without `amr` is refused.
- **Hosts**: only the public hostname and `127.0.0.1:<port>` / `localhost:<port>` are answered; any other `Host` gets
  403 and the connection is closed.
- **Request framing**: a GET or HEAD with a body, any chunked request, or two `Content-Length` headers is refused with
  400 and the connection closed.
- **The `/img` relay** fetches only `https` URLs on `*.mangadex.network`, `uploads.mangadex.org`, or a Weeb Central
  image host a chapter pointed at in the last 30 days. It follows no redirects, connects only to a public address (the
  address it checked, so DNS rebinding gains nothing), passes on only JPEG, PNG, WebP, GIF and AVIF (up to 20 MB, or
  8 MB when the source gives no length), runs at most 6 at a time, and sends a sandbox CSP with the image.
- **Content Security Policy**: the app page's inline script is allowed by its SHA-256 hash, worked out from
  `index.html` whenever the file changes, so an injected script never runs. Other answers get a strict default CSP,
  `X-Frame-Options: DENY`, `nosniff`, `Referrer-Policy: no-referrer` and `X-Robots-Tag: noindex, nofollow`.
- **AniList token**: read on the server only; neither the token nor the account name reaches the page.
- **Source requests** follow redirects only to `https` on the same host and read at most 8 MB per answer.

## Development

```sh
pip install --require-hashes -r requirements.txt
SPHERE_PG=off MANGAVIEWER_DATA=./data python server.py --port 8800 --dry-run
```

- There is no build step: edit `web/index.html` and reload. Files are served with a strong ETag and re-read when they
  change on disk; the CSP hash follows automatically.
- Tests: `python -m unittest discover -s tests` (standard library only). They run on a throwaway data folder with no
  database, and stub out AniList and the webhook, so they never touch live data. The pre-push hook runs them, and
  `node --test tests/rules.test.mjs`: the page's rules for places, chapters and picks (script `rules` in `index.html`).
- Browser tests: `python tests/browser/reader.py` (needs `playwright` and Chromium): the reader at phone size and with a
  TV remote, offline, back online and on a connection that hangs, against a real server with invented sources.
  `python tests/browser/bench.py [<other checkout>]` measures loading, page turns, strip scrolling and memory.
- A `--dry-run` copy on a spare port with `SPHERE_PG=off` is the safe way to try changes against live sources without
  touching AniList or the shared database (`--dry-run` also logs alerts instead of sending them).
- `sphere_auth.py`, `sphere_kit.py` and `web/tv.js` are generated from a shared upstream copy (see the header line in
  each). Don't edit them here.
- If the whole process freezes for 10 seconds or more, every thread's stack is written to the log.
- To change a dependency version: resolve it again and regenerate the hashes, as described at the top of
  `requirements.txt`.

## Deployment

### Container

The [`Dockerfile`](Dockerfile) builds a small image from a digest-pinned `python:3.13-slim-trixie` base:

- installs `requirements.txt` with `--require-hashes --only-binary=:all:` (wheels only),
- copies only `server.py`, `sphere_auth.py`, `sphere_kit.py`, `sphere_pg.py` and `web/`,
- sets `SPHERE_LOG_STDOUT=1`, `MANGAVIEWER_BIND=0.0.0.0`, `MANGAVIEWER_DATA=/data`,
- runs as user `10001:10001` on port `8799`.

```sh
docker build -t manga .
docker run --rm -p 8799:8799 \
  -e DATABASE_URL=postgresql://manga:secret@db:5432/manga \
  -e MANGAVIEWER_HOSTNAME=manga.example.com \
  -e SPHERE_AUTH_PUBLIC_KEY_FILE=/keys/gateway.pub \
  -e SPHERE_AUTH_DIR=/config \
  -v ./keys:/keys:ro -v ./config:/config:ro -v manga-data:/data \
  manga
```

`/data` must be writable by uid 10001 unless the local token comes from a mounted file
(`MANGAVIEWER_LOCAL_TOKEN_FILE`). A `sphere.config.json` that holds only `{"allowedGithubIds": [...]}` is enough for
`SPHERE_AUTH_DIR`.

### Kubernetes

The site runs as a Deployment with two replicas (all shared state is in PostgreSQL), behind the gateway. Points that
matter:

| Concern | Setting |
|---|---|
| Liveness | `GET /livez`: process only, so a database outage doesn't restart-loop the pods |
| Readiness and monitors | `GET /healthz`: includes the database |
| Probe `Host` header | the server answers only its hostname or `127.0.0.1:<port>` / `localhost:<port>`, so HTTP probes must send one of them (for example `Host: 127.0.0.1:8799`) |
| Secrets | `DATABASE_URL`, the AniList file (`MANGAVIEWER_ANILIST_FILE`), the local token (`MANGAVIEWER_LOCAL_TOKEN_FILE`) and the gateway's public key, mounted read-only |
| Owner list | a ConfigMap with `sphere.config.json` holding only `allowedGithubIds`, mounted at `SPHERE_AUTH_DIR` |

### Windows

[`scripts/install.ps1`](scripts/install.ps1) registers a scheduled task that runs `server.py` with `pythonw` on
`127.0.0.1:8799`, at logon and every minute when it is not running, restarted a minute after a crash. It is a fallback
for the container deployment, so it refuses to run without `-Force`.

## Project layout

```
.
├── server.py          the whole server: routes, AniList, MangaDex, Weeb Central, image relay, access checks
├── sphere_pg.py       PostgreSQL key/JSON store with migrations, pooling, health and the JSON fallback
├── sphere_auth.py     verifier for the gateway's X-Sphere-Auth assertion (generated, do not edit)
├── sphere_kit.py      shared helpers: atomic JSON writes, /healthz body (generated, do not edit)
├── web/
│   ├── index.html     the single-page app (HTML, CSS and script in one file)
│   ├── sw.js          service worker: offline shell and saved chapters
│   ├── tv.js          shared TV / remote-control support (generated, do not edit)
│   ├── manifest.json  web app manifest
│   └── icon.svg       site icon
├── docs/
│   └── progress.md    the rules for places, chapters read and picks between devices
├── tests/
│   ├── test_server.py unittest suite (no database, no network)
│   ├── rules.test.mjs the page's rules, run in node
│   ├── progress-vectors.json  the progress rules as examples (run by rules.test.mjs)
│   └── browser/       reader tests in a real browser, and the benchmark
├── scripts/
│   └── install.ps1    Windows scheduled task (fallback copy)
├── requirements.txt   hash-pinned dependencies
└── Dockerfile         container image
```

## Troubleshooting

| Symptom | Likely cause |
|---|---|
| `/healthz` is 503, pages show "The database can't be reached" | PostgreSQL is down or the URL is wrong; the server retries on its own |
| "Busy right now. Try again in a moment." (503) | a source's request queue is full (the pace limit), or all title lookup slots are taken |
| Home says AniList is not connected | no readable `MANGAVIEWER_ANILIST_FILE`, the token expired, or you are a guest (including a local browser tab) |
| "A change made on this PC needs the X-Manga-Token header" (403) | a local POST without the token from `local-token.txt` |
| Every request is 403 `forbidden` | the `Host` header is not the configured hostname or `127.0.0.1:<port>` / `localhost:<port>` |
| Every request is 401 through the gateway | `--hostname` doesn't match the public name, the public key file is missing, or the account is not in `allowedGithubIds` |
| A title shows candidates instead of chapters | no exact match at that source; pick the right candidate (owner only) |

## Credits

- [AniList](https://anilist.co) for titles, covers, search and lists, through its
  [GraphQL API](https://docs.anilist.co).
- [MangaDex](https://mangadex.org) for chapters and pages, through its [API](https://api.mangadex.org/docs/) and
  the MangaDex@Home network.
- [Weeb Central](https://weebcentral.com) for chapters of titles MangaDex doesn't host.

This project hosts no manga itself; pages load from the sources above. It is not affiliated with any of them.

Issues and pull requests are welcome.
