"""Tests for server.py: AniList progress rules, places and history, alerts, the page policy and owner-only routes.

Runs against a throwaway data folder with no database (SPHERE_PG=off: the JSON-file fallback) and never reaches
AniList, the sources or a webhook (each is replaced by a stub). From the repo root:

    "$LOCALAPPDATA/Programs/Python/Python313/python.exe" -m unittest discover -s tests
"""
import base64
import hashlib
import json
import os
import re
import shutil
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA = Path(tempfile.mkdtemp(prefix="manga-test-"))
os.environ.update(SPHERE_PG="off", MANGAVIEWER_DATA=str(DATA), SPHERE_LOG_STDOUT="1",
                  MANGAVIEWER_ANILIST_FILE=str(DATA / "no-anilist.json"), NEWSMAP_DIR=str(DATA),
                  SPHERE_AUTH_DIR=str(DATA), MANGAVIEWER_ALERT_WEBHOOK="")
os.environ.pop("DATABASE_URL", None)
os.environ.pop("DATABASE_POOL_URL", None)
sys.path.insert(0, str(ROOT))
import server  # noqa: E402
import sphere_search  # noqa: E402

MD_CHAPTER = "0b5c3a1e-1111-4222-8333-444455556666"
WC_CHAPTER = "01J0ABCDEFGHJKMNPQRSTVWXYZ"


class FakeAniList:
    """Stands in for anilist_as_user: one title's list entry, and every mutation sent."""

    def __init__(self, progress=0, status=None, chapters=None, media_status="RELEASING"):
        self.progress, self.status, self.chapters, self.media_status = progress, status, chapters, media_status
        self.sent = []

    def __call__(self, query, variables):
        if query.startswith("mutation"):
            self.sent.append(dict(variables))
            self.progress = variables.get("progress", self.progress)
            self.status = variables.get("status", self.status)
            return {"SaveMediaListEntry": {"progress": self.progress, "status": self.status,
                                           "score": variables.get("scoreRaw", 0) / 10}}
        entry = {"status": self.status, "progress": self.progress} if self.status else None
        return {"Media": {"chapters": self.chapters, "status": self.media_status, "mediaListEntry": entry}}


class Base(unittest.TestCase):
    def setUp(self):
        self.saved = server.anilist_as_user, server.DRY_RUN
        server.DRY_RUN = False
        for kv in (server.PLACES, server.HISTORY, server.ALERTS, server.sources, server.PICKS, server.PROGRESS_SETS):
            kv.data.clear()

    def tearDown(self):
        server.anilist_as_user, server.DRY_RUN = self.saved

    def fake(self, **kw):
        server.anilist_as_user = FakeAniList(**kw)
        return server.anilist_as_user


class MarkRead(Base):
    def test_never_moves_progress_down(self):
        al = self.fake(progress=10, status="CURRENT")
        got = server.mark_read(1, 5)
        self.assertFalse(got["changed"])
        self.assertEqual(al.sent, [])

    def test_moves_up_and_reports_what_it_was(self):
        al = self.fake(progress=3, status="PAUSED")
        got = server.mark_read(1, 4)
        self.assertEqual(al.sent, [{"m": 1, "progress": 4, "status": "CURRENT"}])
        self.assertEqual((got["was"], got["wasStatus"]), (3, "PAUSED"))

    def test_stops_at_the_count_and_completes_a_finished_title(self):
        al = self.fake(progress=8, status="CURRENT", chapters=10, media_status="FINISHED")
        server.mark_read(1, 12)
        self.assertEqual(al.sent[-1], {"m": 1, "progress": 10, "status": "COMPLETED"})

    def test_refuses_a_chapter_far_past_the_latest_listed(self):
        self.fake(progress=1, status="CURRENT")
        server.sources.update("1", latest={"n": "20"})
        with self.assertRaises(server.Problem):
            server.mark_read(1, 20 + server.CHAPTER_SLACK + 1)

    def test_rejects_odd_chapters(self):
        self.fake()
        for bad in (0, -1, True, 1.5, "3", 100001):
            with self.assertRaises(server.Problem):
                server.mark_read(1, bad)


class SetProgress(Base):
    def test_can_move_down(self):
        al = self.fake(progress=40, status="CURRENT")
        got = server.set_progress(1, 12)
        self.assertEqual(al.sent, [{"m": 1, "progress": 12, "status": "CURRENT"}])
        self.assertEqual(got["was"], 40)

    def test_undo_puts_the_old_status_back(self):
        al = self.fake(progress=10, status="COMPLETED", chapters=10, media_status="FINISHED")
        server.set_progress(1, 7, "PAUSED")
        self.assertEqual(al.sent[-1], {"m": 1, "progress": 7, "status": "PAUSED"})

    def test_zero_on_a_planned_title_stays_planned(self):
        al = self.fake(progress=0, status=None)
        server.set_progress(1, 0)
        self.assertEqual(al.sent[-1]["status"], "PLANNING")

    def test_no_change_sends_nothing(self):
        al = self.fake(progress=5, status="CURRENT")
        self.assertFalse(server.set_progress(1, 5)["changed"])
        self.assertEqual(al.sent, [])

    def test_validation(self):
        self.fake()
        for ch, status in ((-1, None), (True, None), (1.5, None), (3, "WATCHING"), (3, "")):
            with self.assertRaises(server.Problem):
                server.set_progress(1, ch, status)

    def test_dry_run_sends_nothing(self):
        al = self.fake(progress=2, status="CURRENT")
        server.DRY_RUN = True
        self.assertTrue(server.set_progress(1, 9)["dry"])
        self.assertEqual(al.sent, [])


class Score(Base):
    def test_sends_score_raw(self):
        al = self.fake(progress=1, status="COMPLETED")
        server.set_score(1, 8.5)
        self.assertEqual(al.sent, [{"m": 1, "scoreRaw": 85}])

    def test_refuses_odd_scores(self):
        self.fake(status="CURRENT")
        for bad in (-1, 10.5, 7.25, True, "8", None):
            with self.assertRaises(server.Problem):
                server.set_score(1, bad)

    def test_needs_a_list_entry(self):
        self.fake(status=None)
        with self.assertRaises(server.Problem) as e:
            server.set_score(1, 7)
        self.assertEqual(e.exception.status, 409)


def md_row(n, vol, group="A", date="2024-01-01", cid=None, pages=20):
    """One chapter as MangaDex's feed lists it."""
    return {"id": cid or f"{group}-{vol}-{n}", "attributes": {
        "chapter": n, "volume": vol, "title": "", "pages": pages, "externalUrl": None, "readableAt": f"{date}T00:00:00+00:00"},
        "relationships": [{"type": "scanlation_group", "attributes": {"name": group}}]}


class MangaDexChapters(Base):
    """The list made from MangaDex's feed: one row per chapter, and none lost when each volume starts at 1 again."""

    def setUp(self):
        super().setUp()
        self.kept = server.md_get

    def tearDown(self):
        server.md_get = self.kept
        super().tearDown()

    def rows(self, *feed):
        server.md_get = lambda path, params=None: {"data": list(feed), "total": len(feed)}
        return server._md_chapters("m")

    def test_numbers_that_restart_in_each_volume_keep_every_chapter(self):
        # As the feed sends them: by number, the volumes mixed. (A real anthology there: 73 chapters, 6 numbers.)
        got = self.rows(*[md_row(str(n), v) for n in (1, 2, 3) for v in ("2", "1", "10")])
        self.assertEqual([(r["vol"], r["n"]) for r in got], [(v, n) for v in ("1", "2", "10") for n in (1, 2, 3)])
        self.assertEqual([r["key"] for r in got[:4]], ["v1:1", "v1:2", "v1:3", "v2:1"])
        self.assertEqual([r["abs"] for r in got], list(range(1, 10)))   # as AniList counts them

    def test_groups_who_did_a_volume_each_lose_nothing(self):
        got = self.rows(*[md_row(str(n), v, g) for v, g in (("1", "A"), ("2", "B"), ("3", "C")) for n in (1, 2, 3, 4)])
        self.assertEqual(len(got), 12)

    def test_extras_and_chapters_without_a_volume_stay_in_order(self):
        got = self.rows(md_row("0", "2"), md_row("1", "1"), md_row("1", "2"), md_row("1", None), md_row("1.5", "1"), md_row("2", "1"),
                        md_row("2", "2"), md_row(None, "2", cid="extra"))
        self.assertEqual([(r["vol"], r["n"]) for r in got],
                         [("1", 1), ("1", 1.5), ("1", 2), ("2", 0), ("2", 1), ("2", 2), ("2", None), ("", 1)])
        self.assertEqual([r.get("abs") for r in got], [1, 1.5, 2, 2.5, 3, 4, None, 5])

    def test_numbers_that_go_on_are_as_before(self):
        # Two groups of one chapter, a volume boundary they disagree about, a missing volume: still one row per number,
        # with no key of its own, so what was marked read stays read.
        got = self.rows(md_row("1", "1"), md_row("1", None, "B"), md_row("2", "1"), md_row("3", "1"), md_row("3", "2", "B"),
                        md_row("4", "2"), md_row("5", "2"), md_row("5", "3", "B"))
        self.assertEqual([r["n"] for r in got], [1, 2, 3, 4, 5])
        self.assertTrue(all("key" not in r and "abs" not in r for r in got))

    def test_one_wrong_volume_does_not_split_a_title(self):
        got = self.rows(*[md_row(str(n), "1") for n in range(1, 6)], md_row("1", "2", "B"), *[md_row(str(n), "2") for n in range(6, 11)])
        self.assertEqual([r["n"] for r in got], list(range(1, 11)))

    def test_a_wrong_volume_on_a_title_that_goes_on_does_not_split_it(self):
        # 1 to 47 in five volumes, 48 opens the sixth, and another group files an old chapter under the sixth.
        volumes = [md_row(str(n), str(1 + (n - 1) // 10)) for n in range(1, 48)] + [md_row("48", "6")]
        for wrong in (["40"], ["1"], ["1", "2"], ["46", "47"]):
            got = self.rows(*volumes, *[md_row(n, "6", "B") for n in wrong])
            self.assertEqual([r["n"] for r in got], list(range(1, 49)), wrong)
            self.assertFalse(any("key" in r for r in got), wrong)
        late = self.rows(*volumes[29:], md_row("40", "6", "B"))   # only a part of the title is there
        self.assertEqual([server.counted(r) for r in late], list(range(30, 49)))

    def test_a_group_that_files_a_title_under_other_volumes_does_not_split_it(self):
        got = self.rows(*[md_row(str(n), "1") for n in range(1, 6)], *[md_row(str(n), "2") for n in range(6, 11)],
                        *[md_row(str(n), "2", "B") for n in range(1, 4)])
        self.assertEqual([r["n"] for r in got], list(range(1, 11)))

    def test_one_chapter_in_each_volume(self):
        got = self.rows(*[md_row("1", str(v)) for v in (1, 2, 3, 4)])
        self.assertEqual([r["abs"] for r in got], [1, 2, 3, 4])

    def test_a_long_title_stays_short_enough_to_be_a_mark(self):
        row = md_row(None, "1", cid="x")
        row["attributes"]["title"] = "An extra\u0007 " + "very " * 60 + "long"
        title = self.rows(row)[0]["title"]
        self.assertTrue(server._text(title, 120))

    def test_old_read_marks_go_to_the_chapter_that_was_shown(self):
        # Marks made before were bare numbers. The list then showed one chapter per number: the biggest group's, then
        # the newest. That row carries the old mark; the ones that were hidden are unread.
        feed = [md_row("1", "1", date="2024-01-01"), md_row("1", "2", date="2024-06-01"),
                md_row("2", "1", date="2024-01-02"), md_row("2", "2", date="2024-06-02")]
        self.assertEqual([r["key"] for r in self.rows(*feed) if r.get("old") == "1"], ["v2:1"])
        # A volume uploaded later does not take the mark over.
        later = [*feed, md_row("1", "3", date="2027-02-01"), md_row("2", "3", date="2027-02-02")]
        got = self.rows(*later)
        self.assertEqual([r["key"] for r in got if r.get("old") == "1"], ["v2:1"])
        self.assertEqual([r["key"] for r in got if r.get("old") == "2"], ["v2:2"])

    def test_marks_made_while_a_title_had_one_volume_stay_on_it(self):
        got = self.rows(md_row("1", "1", date="2027-01-01"), md_row("2", "1", date="2027-01-02"),
                        md_row("1", "2", date="2027-03-01"), md_row("2", "2", date="2027-03-02"))
        self.assertEqual([r["key"] for r in got if r.get("old") == "1"], ["v1:1"])

    def test_the_latest_chapter_is_counted_across_volumes(self):
        server.md_get = lambda path, params=None: {"data": [md_row(str(n), v) for n in (1, 2, 3) for v in ("1", "2")], "total": 6}
        kept = server.resolve
        server.resolve = lambda kind, *_: {"match": None, "candidates": [], "error": None,
                                           "chapters": server._md_chapters("m") if kind == "md" else []}
        try:
            server.chapters(9, ["T"], {}, force=True)
        finally:
            server.resolve = kept
        self.assertEqual(server.sources.get("9")["latest"]["n"], "6")


class WeebCentralChapters(Base):
    def test_a_prologue_does_not_share_numbers_with_the_chapters(self):
        # Berserk there: "Prologue 1" to "Prologue 16", then "Chapter 1" on. Newest first, as the site lists them.
        names = ["Chapter 3", "Chapter 2", "Chapter 1", "Special 9", "Prologue 2", "Prologue 1"]
        html = "".join(f'<a href="https://weebcentral.com/chapters/{WC_CHAPTER[:-1]}{i}"><span class="">{n}</span></a>' for i, n in enumerate(names))
        kept, server.wc_get = server.wc_get, lambda *_a, **_k: html
        try:
            got = server._wc_chapters("x")
        finally:
            server.wc_get = kept
        self.assertEqual([(r["n"], r["title"]) for r in got],
                         [(None, "Prologue 1"), (None, "Prologue 2"), (9, "Special 9"), (1, ""), (2, ""), (3, "")])


def place(**kw):
    base = {"id": 7, "src": "md", "cid": MD_CHAPTER, "ch": "3", "n": 3, "p": 5, "total": 20, "done": False,
            "read": ["1", "2"], "title": "A title", "cover": "https://example.org/c.jpg", "updated": 1_000}
    return {**base, **kw}


class Places(Base):
    def test_cleans_what_the_page_sent(self):
        got = server.clean_place(place(cover="javascript:alert(1)", extra="x", mode="strip", title="t" * 400))
        self.assertEqual(got["cover"], "")
        self.assertEqual(got["title"], "")
        self.assertEqual(got["mode"], "strip")
        self.assertNotIn("extra", got)

    def test_refuses_unknown_chapters(self):
        for bad in (place(src="xx"), place(cid="../etc"), place(src="wc", cid=MD_CHAPTER), place(id=True), place(updated=0)):
            with self.assertRaises(server.Problem):
                server.clean_place(bad)
        self.assertEqual(server.clean_place(place(src="wc", cid=WC_CHAPTER))["cid"], WC_CHAPTER)

    def test_newer_wins_and_read_chapters_merge(self):
        server.save_place(place(updated=2_000, p=9, read=["1", "2", "3"]))
        got = server.save_place(place(updated=1_500, p=2, read=["4"]))   # an older device catching up
        self.assertEqual(got["p"], 9)
        self.assertEqual(got["read"], ["1", "2", "3", "4"])

    def test_finishing_a_chapter_is_noted_once(self):
        server.save_place(place(updated=2_000, done=True))
        server.save_place(place(updated=2_001, done=True))   # the same chapter sent again
        items = server.history()["items"]
        self.assertEqual([(i["id"], i["ch"]) for i in items], [(7, "3")])

    def test_a_dropped_entry_is_not_brought_back_by_an_older_copy(self):
        server.save_place(place(updated=1_000))
        server.drop_place(7)
        self.assertEqual(server.save_place(place(updated=1_000))["dropped"], True)
        self.assertTrue(server.all_places()["7"]["dropped"])
        time.sleep(0.005)
        later = server._now_ms() + 10_000
        self.assertNotIn("dropped", server.save_place(place(updated=later)))

    def test_clearing_refuses_older_entries(self):
        server.save_place(place(updated=1_000))
        server.clear_places()
        self.assertEqual(server.all_places(), {})
        self.assertEqual(server.save_place(place(updated=1_000)), {})
        self.assertGreater(server.cleared_at(), 1_000)


class LatePlaces(Base):
    """What a device sends late (it was offline): its times count, never the order things arrive in."""

    def setUp(self):
        super().setUp()
        self.now = server._now_ms()

    def ago(self, minutes):
        return self.now - minutes * 60_000

    def test_a_clock_that_runs_ahead_does_not_win_for_ever(self):
        got = server.save_place(place(updated=self.now + 86_400_000, p=2))
        self.assertLessEqual(got["updated"], server._now_ms())
        self.assertEqual(server.save_place(place(updated=server._now_ms() + 5, p=9))["p"], 9)

    def test_every_chapter_finished_offline_gets_its_own_line_and_time(self):
        done = [{"ch": str(n), "n": n, "src": "md", "at": self.ago(60 - n)} for n in (3, 4, 5)]
        server.save_place(place(updated=self.ago(50), done=True, ch="5", n=5, finished=done))
        server.save_place(place(updated=self.ago(50), done=True, ch="5", n=5, finished=done))   # the answer was lost: sent again
        items = server.HISTORY.get("log")["items"]
        self.assertEqual([i["ch"] for i in items], ["3", "4", "5"])
        self.assertEqual(items[0]["at"], self.ago(57) // 1000)

    def test_late_lines_go_where_they_belong(self):
        server.note_history({"id": 1, "ch": "9"}, now=self.now / 1000)
        server.save_place(place(updated=self.ago(50), finished=[{"ch": "3", "n": 3, "src": "md", "at": self.ago(55)}]))
        self.assertEqual([i["ch"] for i in server.HISTORY.get("log")["items"]], ["3", "9"])

    def test_an_older_place_still_brings_its_chapters_and_lines(self):
        server.save_place(place(updated=self.ago(5), ch="9", n=9, read=["9"], finished=[]))
        got = server.save_place(place(updated=self.ago(90), ch="3", read=["3"], finished=[{"ch": "3", "n": 3, "src": "md", "at": self.ago(90)}]))
        self.assertEqual((got["ch"], sorted(got["read"])), ("9", ["3", "9"]))
        self.assertEqual([i["ch"] for i in server.HISTORY.get("log")["items"]], ["3"])

    def test_a_late_removal_spares_what_was_read_after_it(self):
        server.save_place(place(updated=self.ago(5)))
        server.drop_place(7, self.ago(30))   # removed on a phone offline, half an hour ago
        self.assertNotIn("dropped", server.all_places()["7"])
        server.drop_place(7, self.ago(1))
        self.assertTrue(server.all_places()["7"]["dropped"])

    def test_a_late_clear_spares_what_was_read_after_it(self):
        server.save_place(place(updated=self.ago(5)))
        server.save_place(place(id=8, updated=self.ago(60)))
        server.clear_places(self.ago(30))
        self.assertEqual(list(server.all_places()), ["7"])
        server.clear_places(self.ago(90))   # an even older one, later still: changes nothing
        self.assertEqual(server.cleared_at(), self.ago(30))

    def test_marks_from_before_a_removal_do_not_come_back(self):
        # The phone read on after the PC removed the title, without knowing: its new chapter counts, its old marks do not.
        server.save_place(place(updated=self.ago(60), read=["1", "2"]))
        server.drop_place(7, self.ago(30))
        fin = [{"mark": "3", "ch": "3", "n": 3, "src": "md", "at": self.ago(10)}]
        got = server.save_place(place(updated=self.ago(10), born=self.ago(90), read=["1", "2", "3"], finished=fin))
        self.assertEqual(got["read"], ["3"])
        again = server.save_place(place(updated=self.ago(9), born=self.ago(90), read=["1", "2", "3"], finished=[]))
        self.assertEqual(again["read"], ["3"])
        # A device that began after it is believed as it is.
        self.assertEqual(server.save_place(place(updated=self.ago(8), born=self.ago(20), read=["4"], finished=[]))["read"], ["3", "4"])

    def test_a_wrong_clock_changes_nothing(self):
        # The TV's clock is two days behind. It says what it thinks the time is, so its times are put right here.
        behind = 2 * 86_400_000
        server.save_place(place(updated=self.ago(10), p=5))
        clock = server._now_ms() - behind
        got = server.save_place(place(updated=clock - 60_000, p=9, clock=clock, finished=[
            {"ch": "3", "n": 3, "src": "md", "at": clock - 120_000}]))
        self.assertEqual(got["p"], 9)
        self.assertLess(abs(got["updated"] - self.ago(1)), 2_000)
        self.assertLess(abs(server.HISTORY.get("log")["items"][0]["at"] * 1000 - self.ago(2)), 3_000)
        server.drop_place(7, clock, clock)
        self.assertTrue(server.all_places()["7"]["dropped"])

    def test_a_device_hears_that_another_read_on_meanwhile(self):
        tv = server.place_update(place(updated=self.ago(30), dev="tv"))["place"]
        phone = server.place_update(place(updated=self.ago(20), dev="phone", cid=MD_CHAPTER[:-1] + "9", ch="8", p=3, synced=tv["updated"]))
        self.assertIsNone(phone["other"])
        got = server.place_update(place(updated=self.ago(1), dev="tv", p=6, synced=tv["updated"]))
        self.assertEqual((got["place"]["p"], got["other"]["ch"], got["other"]["p"]), (6, "8", 3))   # its own place wins, but it is told
        self.assertIsNone(server.place_update(place(updated=self.ago(0), dev="tv", p=7, synced=got["place"]["updated"]))["other"])

    def test_odd_finished_lists_are_dropped(self):
        for bad in ("x", [1], [{"ch": "3"}], [{"ch": "3", "at": "now"}], [{"ch": "\x00", "at": 5}]):
            server.save_place(place(updated=self.ago(5), finished=bad))
        self.assertIsNone(server.HISTORY.get("log"))


class LateFinishes(Base):
    """A chapter finished offline reaches AniList later: up only, and never over what was set by hand after it."""

    def test_set_by_hand_after_the_chapter_was_finished(self):
        al = self.fake(progress=9, status="CURRENT")
        before = server._now_ms() - 60_000
        server.set_progress(1, 4)
        al.sent.clear()
        self.assertFalse(server.mark_read(1, 9, before)["changed"])
        self.assertEqual(al.sent, [])
        self.assertTrue(server.mark_read(1, 5, server._now_ms() + 1)["changed"])   # and reading on counts again

    def test_set_by_hand_to_where_it_already_was_counts_too(self):
        al = self.fake(progress=4, status="CURRENT")
        before = server._now_ms() - 60_000
        self.assertFalse(server.set_progress(1, 4)["changed"])
        self.assertFalse(server.mark_read(1, 9, before)["changed"])
        self.assertEqual(al.sent, [])

    def test_the_same_one_twice_is_sent_once(self):
        al = self.fake(progress=1, status="CURRENT")
        at = server._now_ms()
        server.mark_read(1, 2, at)
        self.assertFalse(server.mark_read(1, 2, at)["changed"])
        self.assertEqual(len(al.sent), 1)


PICKED = "01J0P1CKPCKPCKPCKPCKPCKPCK"


class Picks(Base):
    """The title picked by hand at a source, and the source preferred: the owner's, on every device."""

    def setUp(self):
        super().setUp()
        self.kept = server.check_pick, server.resolve, server.info
        server.check_pick = lambda *_: True
        server.chapter_cache.data.clear()

    def tearDown(self):
        server.check_pick, server.resolve, server.info = self.kept
        super().tearDown()

    def test_the_last_choice_wins_whatever_order_they_arrive_in(self):
        server.save_pick({"id": 7, "wc": PICKED, "at": 2_000})
        server.save_pick({"id": 7, "wc": None, "src": "md", "at": 1_000})   # an older one, sent late
        self.assertEqual(server.picks_of(7), {"wc": PICKED, "src": "md"})
        server.save_pick({"id": 7, "wc": None, "at": 3_000})
        self.assertEqual(server.picks_of(7), {"wc": None, "src": "md"})

    def test_one_from_before_picks_were_shared_never_replaces_another(self):
        now = server._now_ms()
        server.save_pick({"id": 7, "wc": PICKED, "at": 1, "clock": now - 5_000_000})
        self.assertEqual(server.PICKS.get("7")["at"]["wc"], 1)
        server.save_pick({"id": 7, "wc": None, "src": "wc", "at": 1, "clock": now})
        self.assertEqual(server.picks_of(7), {"wc": PICKED, "src": "wc"})

    def test_only_real_ids(self):
        for bad in ({"id": 7, "wc": "x"}, {"id": 7, "md": PICKED}, {"id": 7, "src": "xx"}, {"id": "7", "wc": PICKED}, {"id": 7}):
            with self.assertRaises(server.Problem, msg=str(bad)):
                server.save_pick(bad)

    def test_a_title_of_another_entry_is_not_kept(self):
        def refuse(*_):
            raise server.Problem(404, "That title belongs to another AniList entry.")
        server.check_pick = refuse
        with self.assertRaises(server.Problem):
            server.save_pick({"id": 7, "wc": PICKED})
        self.assertEqual(server.picks_of(7), {})

    def test_new_chapters_are_looked_up_in_the_picked_title(self):
        server.save_pick({"id": 7, "wc": PICKED})
        server.resolve = lambda kind, al, titles, pick: {"match": None, "candidates": [], "error": None,
                                                         "chapters": [{"id": "x", "n": 5.0}] if pick == PICKED else []}
        server._warm(7, ["T"])
        self.assertEqual(server.sources.get("7")["latest"]["n"], "5")


class History(Base):
    def test_counts(self):
        now = 1_800_000_000
        for days_ago, ch in ((0, "1"), (2, "2"), (10, "3"), (100, "4")):
            server.note_history({"id": 1, "ch": ch, "title": "x"}, now=now - days_ago * 86400)
        stats = server.history(now=now)["stats"]
        self.assertEqual((stats["week"], stats["month"], stats["year"], stats["total"]), (2, 3, 4, 4))

    def test_the_same_chapter_again_later_counts_again(self):
        server.note_history({"id": 1, "ch": "1"}, now=1_000_000)
        self.assertFalse(server.note_history({"id": 1, "ch": "1"}, now=1_000_100))
        self.assertTrue(server.note_history({"id": 1, "ch": "1"}, now=1_000_000 + server.HISTORY_REPEAT + 1))


class Alerts(Base):
    def test_first_sighting_only_records(self):
        sent = []
        self.assertFalse(server.check_alert(5, "T", 10, 12, send=sent.append))
        self.assertEqual(sent, [])

    def test_a_new_chapter_is_announced_once(self):
        sent = []
        server.check_alert(5, "T", 10, 12, send=sent.append)
        self.assertTrue(server.check_alert(5, "T", 10, 13, send=sent.append))
        self.assertFalse(server.check_alert(5, "T", 10, 13, send=sent.append))
        self.assertEqual(len(sent), 1)
        self.assertIn("chapter 13 (3 unread)", sent[0])
        self.assertIn("/manga/5?go=next", sent[0])

    def test_nothing_when_already_read(self):
        sent = []
        server.check_alert(5, "T", 10, 10, send=sent.append)
        self.assertFalse(server.check_alert(5, "T", 15, 15, send=sent.append))
        self.assertEqual(sent, [])

    def test_only_a_discord_webhook_counts(self):
        good = "https://discord.com/api/webhooks/123456789/" + "a" * 40
        for value, on in ((good, True), ("https://example.org/api/webhooks/1/x", False), ("", False),
                          (good.replace("https", "http"), False)):
            os.environ["MANGAVIEWER_ALERT_WEBHOOK"] = value
            self.assertEqual(server.alerts_on(), on, value)
        os.environ["MANGAVIEWER_ALERT_WEBHOOK"] = ""


def media(al, title, **kw):
    return {"id": al, "isAdult": False, "format": "MANGA", "type": "MANGA", "title": {"english": title}, **kw}


class FakeSearch:
    def __init__(self, ids):
        self.ids = ids

    def by_text(self, query, limit=20):
        return [(i, 1.0) for i in self.ids]

    def like(self, item_id, limit=20):
        return self.ids


class Meaning(Base):
    """Search by meaning and "More like this": what the page gets, with AniList and the vectors replaced."""

    def setUp(self):
        super().setUp()
        self.kept = server.anilist, server.SEARCH
        self.asked = []
        server.cache.data.clear()

    def tearDown(self):
        server.anilist, server.SEARCH = self.kept
        server.cache.data.clear()
        super().tearDown()

    def answer(self, ids, **data):
        def anilist(query, variables, token=None):
            self.asked.append((query, variables))
            return data
        server.anilist, server.SEARCH = anilist, FakeSearch(ids)

    def test_title_matches_come_before_meaning(self):
        self.answer([5, 6, 1], Page={"media": [media(2, "Bread"), media(1, "Monster Hunt")]},
                    near={"media": [media(6, "Six"), media(5, "Five"), media(1, "Monster Hunt")]})
        self.assertEqual([m["id"] for m in server.find("monster")], [1, 2, 5, 6])
        self.assertEqual(len(self.asked), 1)   # both lists in one AniList request

    def test_a_description_puts_meaning_first(self):
        self.answer([5, 6], Page={"media": [media(2, "Bread")]}, near={"media": [media(6, "Six"), media(5, "Five")]})
        self.assertEqual([m["id"] for m in server.find("a boy who bakes for ghosts")], [5, 2, 6])

    def test_filters_hold_for_meaning_too(self):
        self.answer([5, 6, 7], Page={"media": []}, near={"media": [
            media(5, "Adult", isAdult=True), media(6, "Novel", format="NOVEL"), media(7, "Fine")]})
        self.assertEqual([m["id"] for m in server.find("some story about things")], [7])
        self.assertIn("near: Page(perPage: 50) { media(id_in: $near, type: MANGA, isAdult: false, format_not: NOVEL)", self.asked[0][0])

    def test_without_vectors_the_query_is_the_old_one(self):
        self.answer([], Page={"media": [media(2, "Bread")]})
        self.assertEqual([m["id"] for m in server.find("bread")], [2])
        self.assertNotIn("near", self.asked[0][0])
        self.assertEqual(self.asked[0][1], {"q": "bread"})

    def test_more_like_this_follows_the_recommendations(self):
        self.answer([2, 3, 4, 5, 6, 9], Media={**media(9, "Nine"),
                    "relations": {"edges": [{"relationType": "SEQUEL", "node": media(2, "Sequel")}]},
                    "recommendations": {"nodes": [{"mediaRecommendation": media(3, "Liked")}]}},
                    near={"media": [media(6, "Novel", format="NOVEL"), media(5, "Five"), media(4, "Four"), media(3, "Liked"),
                                    media(2, "Sequel"), media(9, "Nine")]})
        got = server.info(9)
        self.assertEqual([m["id"] for m in got["related"]], [2])
        self.assertEqual([m["id"] for m in got["recommended"]], [3, 4, 5])

    def test_search_is_quiet_without_a_database(self):
        real = sphere_search.Search(server.DB, lambda *_: None)
        self.assertEqual((real.by_text("a sad robot"), real.like(1)), ([], []))

    def test_a_failing_search_is_logged_and_left_out(self):
        said = []
        real = sphere_search.Search(server.DB, said.append)
        real.on = lambda: True   # no pool behind it: the query itself fails
        self.assertEqual(real.by_text("a sad robot"), [])
        self.assertEqual(len(said), 1)

    def test_a_catalogue_row(self):
        got = server.catalogue_item({"attributes": {
            "links": {"al": "77"}, "title": {"ja-ro": "Tabi"}, "altTitles": [{"en": "Journey"}, {"ru": "x"}, {"en": "Tabi"}],
            "description": {"en": "A walk with [a friend](https://x.example).\n\n---\n**Links:** shop"},
            "tags": [{"attributes": {"name": {"en": "Drama"}}}]}}, 4)
        self.assertEqual(got, {"id": 77, "titles": ["Tabi", "Journey"], "body": "A walk with a friend.", "position": 4, "tags": ["Drama"]})
        self.assertIsNone(server.catalogue_item({"attributes": {"links": None, "description": []}}, 0))


class Vectors(unittest.TestCase):
    def test_the_model_file(self):
        m = sphere_search.model()
        self.assertEqual((m.rows, m.dims), (29528, 256))
        self.assertEqual(m.tokens("Caf\u00e9 na\u00efve!"), m.tokens("cafe naive !"))   # accents and case do not matter
        self.assertIsNone(m.dense(""))

    def test_near_things_are_nearer(self):
        dense = sphere_search.model().dense
        dot = lambda a, b: sum(x * y for x, y in zip(dense(a), dense(b)))  # noqa: E731
        self.assertGreater(dot("swordsman hunting demons", "a samurai fights monsters"), dot("swordsman hunting demons", "baking bread at school"))
        self.assertAlmostEqual(dot("one", "one"), 1, places=6)

    def test_sparse_literals(self):
        dense, sparse, terms = sphere_search.vectors("Dragons and dragon hunting")
        self.assertEqual(len(terms), 2)   # dragon, hunt
        self.assertRegex(sparse, r"^\{\d+:[\d.]+,\d+:[\d.]+\}/1000000000$")
        self.assertEqual(dense.count(","), 255)
        self.assertIsNone(sphere_search.vectors(""))


@unittest.skipUnless(os.environ.get("SEARCH_TEST_DATABASE_URL"), "needs SEARCH_TEST_DATABASE_URL (a throwaway database with vector)")
class VectorTables(unittest.TestCase):
    """The indexer and the two queries on a real PostgreSQL. Empties the search tables of that database."""

    def test_index_search_and_resume(self):
        url = os.environ["SEARCH_TEST_DATABASE_URL"]
        connect = lambda: server.sphere_pg.psycopg.connect(url, autocommit=True)  # noqa: E731

        class Db:
            enabled, ready, conn = True, threading.Event(), staticmethod(connect)
        Db.ready.set()
        search = sphere_search.Search(Db, print)
        with connect() as c:
            c.execute("drop table if exists search_vectors, search_terms, catalog")
            self.assertEqual(search.by_text("anything"), [])   # no tables yet
            search.checked = 0
            self.assertTrue(search.setup(c))
            rows = [{"id": 1, "titles": ["Blade"], "tags": ["Action"], "body": "A swordsman hunts demons."},
                    {"id": 2, "titles": ["Bun"], "tags": ["Cooking"], "body": "A girl opens a bakery."},
                    {"id": 3, "titles": ["Ronin"], "tags": ["Action"], "body": "A samurai fights monsters."}]
            search.store(c, rows)
            self.assertEqual(search.build(c, batch=2, rest=0), 3)
            self.assertEqual(search.build(c, rest=0), 0)   # nothing to do again
            self.assertEqual(search.by_text("bakery girl")[0][0], 2)
            self.assertEqual(search.by_text("samurai")[0][0], 3)
            self.assertEqual(search.like(1, 1), [3])
            self.assertEqual(search.like(99), [])
            rows[1]["body"] = "A girl trains dragons."
            search.store(c, rows)
            self.assertEqual(search.build(c, rest=0), 1)   # only the changed one
            self.assertEqual(search.by_text("dragons")[0][0], 2)
            c.execute("insert into search_vectors select id, 'old', dims, dense, sparse, hash from search_vectors")
            search.build(c, rest=0)
            self.assertEqual(c.execute("select array_agg(distinct model) from search_vectors").fetchone()[0], [sphere_search.MODEL])


class PagePolicy(unittest.TestCase):
    def test_crlf_copy_hashes_like_the_browser(self):
        lf = b"<html><script>\nlet a = 1;\nlet b = 2;\n</script></html>"
        crlf = lf.replace(b"\n", b"\r\n")
        want = base64.b64encode(hashlib.sha256(b"\nlet a = 1;\nlet b = 2;\n").digest()).decode()
        self.assertIn(want, server.app_csp(lf, '"lf"'))
        self.assertIn(want, server.app_csp(crlf, '"crlf"'))

    def test_the_real_page_has_every_inline_script_hashed(self):
        raw = (ROOT / "web" / "index.html").read_bytes()
        csp = server.app_csp(raw, '"real"')
        self.assertEqual(csp.count("'sha256-"), len(server.INLINE_SCRIPT.findall(raw)))


class Routes(Base):
    """The HTTP routes, on a spare port: this PC without the token is a guest; with it, the owner."""

    @classmethod
    def setUpClass(cls):
        cls.httpd = server.Server(("127.0.0.1", 0), server.Handler)
        port = cls.httpd.server_address[1]
        cls.httpd.hostname = "manga.example"
        cls.httpd.local_hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}
        cls.httpd.hosts = {cls.httpd.hostname} | cls.httpd.local_hosts
        cls.httpd.gate = server.Gate()
        cls.base = f"http://127.0.0.1:{port}"
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()

    def call(self, path, body=None, token=False):
        headers = {"Accept": "application/json"}
        if token:
            headers[server.LOCAL_TOKEN_HEADER] = server.LOCAL_TOKEN
        data = None
        if body is not None:
            data, headers["Content-Type"] = json.dumps(body).encode(), "application/json"
        req = urllib.request.Request(self.base + path, data=data, headers=headers, method="POST" if body is not None else "GET")
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status, r.headers, r.read()
        except urllib.error.HTTPError as e:
            with e:
                return e.code, e.headers, e.read()

    def test_a_guest_changes_nothing(self):
        self.fake(progress=1, status="CURRENT")
        for path, body in (("/api/read", {"id": 1, "ch": 2}), ("/api/progress", {"id": 1, "ch": 0}),
                           ("/api/score", {"id": 1, "score": 5}), ("/api/place", place()), ("/api/places/clear", {}),
                           ("/api/pick", {"id": 1, "wc": PICKED})):
            self.assertEqual(self.call(path, body)[0], 403, path)
        self.assertEqual(server.anilist_as_user.sent, [])
        self.assertEqual((server.PLACES.data, server.PICKS.data), ({}, {}))

    def test_a_guest_sees_no_places_or_history(self):
        server.save_place(place())
        server.PICKS.put("7", {"wc": PICKED, "at": {"wc": 1}})
        server.note_history({"id": 1, "ch": "1"})
        got = json.loads(self.call("/api/places")[2])
        self.assertEqual((got["places"], got["cleared"], got["picks"]), ({}, 0, {}))
        self.assertEqual(json.loads(self.call("/api/history")[2])["items"], [])

    def test_the_owner_keeps_places_and_history(self):
        status, _, body = self.call("/api/place", place(done=True), token=True)
        self.assertEqual(status, 200, body)
        got = json.loads(self.call("/api/places", token=True)[2])
        self.assertEqual(got["places"]["7"]["cid"], MD_CHAPTER)
        self.assertEqual(json.loads(self.call("/api/history", token=True)[2])["stats"]["total"], 1)
        self.assertEqual(self.call("/api/place", {"id": 7, "drop": True}, token=True)[0], 200)
        self.assertTrue(json.loads(self.call("/api/places", token=True)[2])["places"]["7"]["dropped"])

    def test_a_stored_pick_is_used_for_the_owner_only(self):
        asked, kept = [], (server.info, server.chapters)
        server.info = lambda i: {"romaji": "T", "english": "", "title": "T"}
        server.chapters = lambda al, titles, picks, *_a, **_k: asked.append(picks) or {"sources": {}, "prefer": "md"}
        server.PICKS.put("7", {"wc": PICKED, "at": {"wc": 1}})
        try:
            other = PICKED[:-1] + "A"
            self.call("/api/chapters?id=7", token=True)
            self.call(f"/api/chapters?id=7&wc={other}", token=True)   # a device that has not heard of it yet
            self.call(f"/api/chapters?id=8&wc={other}", token=True)   # nothing stored: what the page asks
            self.call(f"/api/chapters?id=7&wc={other}")
        finally:
            server.info, server.chapters = kept
        self.assertEqual([p["wc"] for p in asked], [PICKED, PICKED, other, None])

    def test_the_answer_says_what_time_it_is_here(self):
        now = json.loads(self.call("/api/places", token=True)[2])["now"]
        self.assertLess(abs(now - server._now_ms()), 5_000)

    def test_the_owner_sets_progress_and_score(self):
        al = self.fake(progress=9, status="CURRENT")
        self.assertEqual(self.call("/api/progress", {"id": 3, "ch": 4}, token=True)[0], 200)
        self.assertEqual(self.call("/api/score", {"id": 3, "score": 7.5}, token=True)[0], 200)
        self.assertEqual(al.sent, [{"m": 3, "progress": 4, "status": "CURRENT"}, {"m": 3, "scoreRaw": 75}])
        self.assertEqual(self.call("/api/progress", {"id": "3", "ch": 4}, token=True)[0], 400)

    def test_a_large_place_fits_and_a_huge_body_does_not(self):
        big = place(read=[str(n) for n in range(3000)])
        self.assertEqual(self.call("/api/place", big, token=True)[0], 200)
        self.assertEqual(self.call("/api/progress", {"id": 1, "ch": 1, "pad": "x" * 5000}, token=True)[0], 400)

    def test_the_service_worker_has_its_own_policy(self):
        status, headers, _ = self.call("/sw.js")
        self.assertEqual(status, 200)
        self.assertEqual(headers["Content-Security-Policy"], server.SW_CSP)
        self.assertTrue(headers["Content-Type"].startswith("text/javascript"))

    def test_every_stylesheet_the_page_links_is_served(self):
        # The page links its shared stylesheets: each must be a route, asked again on every load (no stale copy).
        links = re.findall(r'<link rel="stylesheet" href="([^"]+)">', (ROOT / "web" / "index.html").read_text("utf-8"))
        self.assertEqual(links, ["/sphere-ui.css", "/sphere-media.css"])
        for path in links:
            status, headers, body = self.call(path)
            self.assertEqual(status, 200, path)
            self.assertTrue(headers["Content-Type"].startswith("text/css"), path)
            self.assertEqual(headers["Cache-Control"], "no-cache", path)
            self.assertEqual(body, (ROOT / "web" / path.lstrip("/")).read_bytes(), path)

    def test_a_foreign_origin_is_refused(self):
        # Not "this PC" even with the token, and with no gateway assertion either: not signed in at all.
        server.save_place(place())
        req = urllib.request.Request(self.base + "/api/places", headers={"Origin": "https://evil.example",
                                                                         server.LOCAL_TOKEN_HEADER: server.LOCAL_TOKEN})
        with self.assertRaises(urllib.error.HTTPError) as e:
            urllib.request.urlopen(req, timeout=10)
        e.exception.close()
        self.assertEqual(e.exception.code, 401)


def tearDownModule():
    shutil.rmtree(DATA, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
