<img src="web/icon.svg" width="64" height="64" alt="">

# manga.spherein.space

A manga tracker and reader that works in a phone browser, built the way AnimeViewer is. AniList
supplies the titles, covers and your lists. The chapters come from **MangaDex** or **Weeb Central**,
and the reader is modelled on DoujinVault's.

```
browser ─► (Cloudflare ─► cloudflared ─► sphere-auth :8700) ─► MangaViewer 127.0.0.1:8799
                                                               ├ AniList GraphQL (type MANGA; your token from NewsMap)
                                                               ├ MangaDex API ─► pages from MangaDex@Home, loaded by the browser
                                                               └ Weeb Central ─► pages from its image hosts, loaded by the browser
```

## What it does

- **Home**: Continue reading. This merges your places on this device with the AniList **Reading** list
  (Rereading counts too) and shows "N new" once the latest chapter is known. It also has MangaDex's
  newest chapters, Trending, and Popular manhwa.
- **Browse**: AniList trending, popular, top rated and new, filtered by manga, manhwa or manhua.
- **Search**: AniList search (light novels and adult titles are left out).
- **/manga/&lt;AniList id&gt;**: details, related titles and recommendations, plus the chapter list with
  a MangaDex / Weeb Central switch. Chapters already read are marked, from AniList progress and from
  this device. The button says Start, Continue (with the page) or Read Ch. N+1.
- **Reader** (`/manga/<id>/<md|wc>/<chapter>?p=N`):
  - **Pages** mode: tap the sides, use ← → or swipe. Right-to-left is an option. Fit the whole page
    or the width.
  - **Long strip** mode: the default for manhwa and manhua.
  - A page grid (DoujinVault's thumbnail wall), a page slider, and previous/next chapter.
  - The next pages and the next chapter's pages load ahead. Your page in each chapter is remembered
    on this device.
  - A MangaDex data-saver option. Tapping the middle hides the bars.
  - Keys: Space/PgDn, Home/End, `[` `]` for chapters, `G` for the grid, Esc to go back.
- **Progress**: reaching the last page of a chapter moves AniList progress up to that chapter. It never
  moves progress down. Planned, paused or dropped titles become Reading, and reaching the last chapter
  of a finished title marks it Completed (`POST /api/read`). `--dry-run` logs the change instead of
  sending it.
- **My list** (`/library?s=reading|planning|completed|paused|dropped|here`): your AniList manga lists,
  plus what you have read on this device.
- **TV mode**: the shared `web/tv.js` (a copy of AnimeViewer's master) and `html.tv` sizes. The reader
  takes ←/→ for pages. ↑ at the top reaches the bar, and Back closes the sheets before leaving the
  reader.

## Sources

| | MangaDex | Weeb Central |
|---|---|---|
| Matching | `links.al` on MangaDex's manga record (exact), else an exact title | the series page links `anilist.co/manga/<id>` (exact), else an exact title |
| Chapters | the English chapters MangaDex itself hosts (`includeExternalUrl=0`), one per chapter number, preferring the group with the most chapters | the full chapter list |
| Pages | `/at-home/server/<chapter>`: the browser loads them from `*.mangadex.network` directly (CORS is open) | the browser loads them directly from its image hosts (no Referer needed) |
| Good for | fan translations, manhwa/manhua | licensed titles that MangaDex has removed (Frieren, One Piece, …) |

Matches are stored in `sources.json` (14 days). The one with the higher chapter number is the default,
and the choice is remembered per title. If a source finds no exact match, the page lists its candidates
so you can pick the right one. A page that fails to load directly is fetched through `/img`, which only
fetches from hosts those sources pointed at. A MangaDex@Home server that went away gets a fresh one.
MangaDex calls are paced at 4 requests a second, Weeb Central at 3 a second, AniList at about one a
second.

## Running

| | |
| --- | --- |
| Public | https://manga.spherein.space behind the sphere-auth gateway (`enforce`): sign in at auth.spherein.space; the site trusts the gateway's `X-Sphere-Auth` header, so it needs no GitHub app of its own |
| Service | scheduled task **SphereManga** (`scripts/install.ps1`): pythonw runs `server.py --port 8799` at logon and every 5 minutes if it is not running, and again a minute after a crash |
| Tunnel | the shared script in auth-spherein-space: `npm run tunnel-add -- manga.spherein.space` (or `node scripts/tunnel-add.mjs remove manga.spherein.space`; one ingress rule + DNS record; every other hostname is probed before and after, and the ingress is restored if any got worse) |
| Status | `manga` entry in Nova's `config.json` `services` (status.spherein.space, Nova's repair loop) |

Restart: stop the pythonw process running this `server.py`, then `schtasks /Run /TN SphereManga`.


Python 3.10+, standard library only:

```
python server.py                    # http://127.0.0.1:8799, for https://manga.spherein.space
python server.py --port 8800 --dry-run   # a test copy that never changes AniList
```

- Requests from loopback with `Host: 127.0.0.1:<port>` (or `localhost:<port>`) and none of the headers
  Cloudflare or the gateway add (`Cf-*`, `X-Forwarded-*`, `X-Sphere-Auth`) need no sign-in (for tests on
  this PC). A GET/HEAD with a body, or any chunked request, is refused with 400 and the connection closed.
- Through the tunnel the only way in is the sphere-auth gateway: every request needs its v2 `X-Sphere-Auth`
  assertion, pinned to this site's host and signed for one of NewsMap's `ADMIN_GITHUB_IDS`. There is no
  sign-in of its own (no GitHub app, no cookies); `/login` only points at the gateway.
- A sphere-auth **guest link** (`amr: ["guest"]`) can browse and read, but sees AniList as not connected
  and cannot change progress.
- `/img` follows no redirects, passes on only JPEG/PNG/WebP/GIF/AVIF (up to 20 MB), and sends a sandbox CSP.
  The app page's CSP allows its inline script by hash, worked out from `index.html` on every change.
- The AniList token is NewsMap's `data/anilist.json`, opened with DPAPI as the same Windows user. It
  never reaches the page, and neither does the AniList account name.
- State lives in `%LOCALAPPDATA%\MangaViewer\` (`sources.json`, `server.log`), and
  `MANGAVIEWER_DATA` overrides that folder.
