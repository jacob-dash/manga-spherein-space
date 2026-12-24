# Reading progress: places, chapters read, AniList, picks

What a phone, a PC and a TV agree on, also when one of them was offline. The page's half is the script block `rules` in
`web/index.html` (plain functions: no page, storage or clock), the server's is `place_update`, `mark_read` and
`save_pick` in `server.py`. The examples are `tests/progress-vectors.json`; change a rule there first. West's rules
(`docs/progress.md` in its repo) are the family's; where manga differs, the last section says so and why.

## Chapters
- A chapter is marked read by its number ("12", "12.5"). Where the numbers start again in each volume it is marked by
  volume and number ("v2:3"), and AniList is told its number counted through the volumes. The server decides which
  titles those are, from the numbers (`restarts`): MangaDex's own flag for it is not filled in. It asks for clear signs,
  because a title split by mistake tells AniList wrong numbers.
- A bare number marked on such a title before 26 December 2026 belongs to the one chapter that was listed under it then
  (`old` on its row). No mark is rewritten or deleted.
- "Prologue 3" beside a "Chapter 3" goes by its name and AniList is not told a number.

## Who wins
| What | Rule |
|---|---|
| Where you are in a title | the newest action wins, on whatever device |
| Chapters read | everything read on any device counts; a merge never takes one away |
| History | one line per chapter, at the time it was finished, wherever and whenever it is reported |
| AniList progress | only up, except by hand; one set by hand beats every chapter finished before it |
| Removing a title, clearing the places | beats what was done before it, spares what was done after it |
| Titles picked by hand, preferred source | the last choice per field wins; "automatic" is a choice too. One made before 25 December 2026 has no time and only fills a gap |

A device whose place gave way is not moved while someone reads on it: it says where the other one is and offers to go.

## Time
Every report carries the device's own clock as it is sent (`clock`), so the server knows how long ago each thing
happened and works out its own time from that. A wrong clock changes nothing, and nothing can be dated in the future.

## Sending
- Whatever has to reach the server stays on the device until the server has answered for it: a place is `dirty`, a
  finished chapter is in the entry's `fin`, the rest (AniList, removals, picks) is in the outbox (`manga.outbox`).
- It is sent at once; again after 5 s and then more slowly, up to every 5 minutes; when the connection returns; when the
  page is shown; at the next visit. If the page is closed first, the service worker sends it (Background Sync, in
  Chrome and Android browsers; elsewhere it goes at the next visit).
- Only this site's own JSON answer counts as one. A sign-in page or the tunnel's error page means "later".
- A server from before this (during a rolling update, or after going back) does not know every report: those wait too.
- So a report can arrive late, twice, or after newer ones. All of them are safe to repeat.

## Reading a saved chapter
Its pages come from the saved copy first, online too. Pictures are kept by what does not change in their address
(MangaDex hands out another server each time). A chapter counts as saved only when every page is there; a save that was
cut short goes on where it stopped. For the rest, the saved copy is shown when the connection has not answered after 4
seconds; the page then asks again and shows what is new.

## Where manga differs from west
- One place per title, not per chapter; the page inside each chapter is remembered on its own device only.
- Devices send their entry (merged by the rules above), not single events. Finished chapters are sent as events.
- There is no "watching again" round and no taking a mark off: AniList's Rereading covers it.

## Going back to the version before
The new tables (`picks`, `progress_sets`) are extra; the old version ignores them, and extra fields in `places`. It reads
and writes the same rows, so it can be deployed again at any time. Marks like "v2:3" then simply match nothing, and chapters saved for offline with the new
version do not open offline until it is back or they are saved again.
