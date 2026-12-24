"""The reader in a real browser: a phone and a TV with a remote, online, offline and with a connection that hangs.

    heavy -n manga "$LOCALAPPDATA/Programs/Python/Python313/python.exe" tests/browser/reader.py [-k name]

Needs Playwright and its Chromium; not part of the pre-push hook (it takes about two minutes). Everything runs against
fake.py: nothing reaches AniList, the sources or the internet. One browser, closed at the end whatever happens.
"""
import json
import re
import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import fake  # noqa: E402
from fake import PAGED, SPLIT, STRIP, UNMATCHED, md_id  # noqa: E402
from playwright.sync_api import sync_playwright  # noqa: E402

PHONE = {"viewport": {"width": 390, "height": 844}, "device_scale_factor": 2, "is_mobile": True, "has_touch": True}
TV = {"viewport": {"width": 1920, "height": 1080},
      "user_agent": "Mozilla/5.0 (SMART-TV; LINUX; Tizen 6.0) AppleWebKit/537.36 (KHTML, like Gecko) Version/6.0 TV Safari/537.36"}
PC = {"viewport": {"width": 1280, "height": 800}}
AT = "() => [location.pathname + location.search, document.querySelector('#rCh').textContent, document.querySelector('#rNow').textContent]"
SHOWN = "() => { const i = document.querySelector('#rPaged img'); return i && i.complete && i.naturalWidth > 0 && !i.classList.contains('bad'); }"


def setUpModule():
    global app, play, browser
    app = fake.App()
    play = sync_playwright().start()
    browser = play.chromium.launch(args=app.browser_args())


def tearDownModule():
    try:
        browser.close()
    finally:
        play.stop()
        app.close()


class Device:
    """One phone, TV or PC: a browser profile of its own."""

    def __init__(self, test, kind=PHONE, guest=False):
        self.test = test
        self.ctx = browser.new_context(ignore_https_errors=True, **kind)
        self.ctx.set_default_timeout(12000)
        if guest:
            self.ctx.add_cookies([{"name": "guest", "value": "1", "url": app.base}])
        self.errors = []
        self.page = self.open_page()
        test.addCleanup(self.ctx.close)

    def open_page(self):
        page = self.ctx.new_page()
        page.on("pageerror", lambda e: self.errors.append(str(e)))
        page.on("dialog", lambda d: d.accept())
        return page

    def go(self, path="/"):
        self.page.goto(app.base + path)
        return self

    def worker(self):
        """Waits until the service worker runs this page."""
        self.page.evaluate("async () => { await navigator.serviceWorker.ready; if (!navigator.serviceWorker.controller) "
                           "await new Promise(r => navigator.serviceWorker.addEventListener('controllerchange', r)); }")
        return self

    def read(self, al, n, p=None, src="md"):
        self.go(f"/manga/{al}/{src}/{md_id(al, n)}" + (f"?p={p}" if p else ""))
        return self.shown()

    def shown(self):
        return self.wait(SHOWN)

    def wait(self, js, arg=None, seconds=12):
        """Until js (a function) is true. Not Playwright's wait_for_function: the page's policy forbids its eval."""
        end = time.monotonic() + seconds
        while not self.page.evaluate(js, arg):
            if time.monotonic() > end:
                raise AssertionError(f"not within {seconds} s: {js} {arg or ''} (at {self.page.evaluate(AT)})")
            self.page.wait_for_timeout(50)
        return self

    def at(self):
        """(chapter shown in the bar, page number)"""
        return self.page.inner_text("#rCh"), self.page.inner_text("#rNow")

    def wait_at(self, ch, page):
        self.wait("([c, p]) => document.querySelector('#rCh').textContent === c && document.querySelector('#rNow').textContent === p",
                  [ch, str(page)])

    def key(self, *keys, wait=60):
        for k in keys:
            self.page.keyboard.press(k)
            self.page.wait_for_timeout(wait)

    def tap(self, x=0.9, y=0.5):
        v = self.page.viewport_size
        self.page.touchscreen.tap(v["width"] * x, v["height"] * y)
        self.page.wait_for_timeout(80)

    def lose(self, how="down"):
        app.set_net(how)
        if how == "down":
            self.ctx.set_offline(True)

    def back_online(self):
        app.set_net("up")
        self.ctx.set_offline(False)

    def worker_offline(self, off):
        """Playwright's offline switch leaves the service worker connected: cut this device's own worker too."""
        if self.ctx.service_workers:
            self.ctx.service_workers[0].evaluate("off => { self.realFetch ??= self.fetch; self.fetch = off ? () => Promise.reject(new TypeError('offline')) : self.realFetch; }", off)

    def background_sync(self):
        """What the browser does when the connection returns: a sync event to the worker, page or no page."""
        page = self.ctx.new_page()   # only to reach the worker's DevTools; it never opens the site
        cdp = self.ctx.new_cdp_session(page)
        found = {}
        cdp.on("ServiceWorker.workerRegistrationUpdated", lambda e: found.update({r["scopeURL"]: r["registrationId"] for r in e["registrations"]}))
        cdp.send("ServiceWorker.enable")
        page.wait_for_timeout(300)
        for scope, reg in found.items():
            if scope.startswith(app.base):
                cdp.send("ServiceWorker.dispatchSyncEvent", {"origin": app.base, "registrationId": reg, "tag": "manga-outbox", "lastChance": False})
        page.close()

    def place(self, al):
        return self.page.evaluate("k => (JSON.parse(localStorage.getItem('manga.library')) || {})[k]", str(al))

    def save_offline(self, al, chapters=3):
        self.go(f"/manga/{al}").worker()
        self.page.click("#chSave")
        self.wait("n => document.querySelectorAll('.chrow.saved').length >= n", chapters, 30)
        return self


def until(check, seconds=8, what=""):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if check():
            return
        browser.contexts[0].pages[0].wait_for_timeout(60) if browser.contexts and browser.contexts[0].pages else time.sleep(0.06)
    raise AssertionError(f"not within {seconds} s: {what or check}")


def stored(al):
    return fake.server.PLACES.get(str(al)) or {}


def progress(al):
    return app.entries[al]["progress"]


class Base(unittest.TestCase):
    def setUp(self):
        app.reset()

    def device(self, kind=PHONE, **kw):
        d = Device(self, kind, **kw)
        self.addCleanup(lambda: self.assertEqual(d.errors, []))
        return d


class Reading(Base):
    def test_phone_resumes_where_it_was(self):
        d = self.device().read(PAGED, 1)
        d.tap()
        d.tap()
        d.wait_at("Ch. 1", 3)
        d.go("/")
        d.page.click("#continueRail .wide")
        d.shown().wait_at("Ch. 1", 3)

    def test_phone_reads_on_into_the_next_chapter(self):
        d = self.device().read(PAGED, 1, 7)
        d.tap()          # page 8, the last
        d.tap()          # the end card
        d.page.wait_for_selector("#rEnd .primary")
        d.page.tap("#rEnd .primary")
        d.wait_at("Ch. 2", 1)
        until(lambda: progress(PAGED) == 1, what="AniList at 1")
        d.go(f"/manga/{PAGED}")
        d.page.wait_for_selector(".chrow.read")
        self.assertEqual(d.page.locator(".chrow.read").count(), 1)

    def test_every_chapter_of_an_anthology_can_be_read_in_order(self):
        d = self.device().go(f"/manga/{SPLIT}")
        d.page.wait_for_selector(".chrow")
        self.assertEqual(d.page.locator(".chrow").count(), 6)
        d.page.click("#readMain")
        d.shown().wait_at("Ch. 1 (vol. 1)", 1)
        for want in ("Ch. 2 (vol. 1)", "Ch. 3 (vol. 1)", "Ch. 1 (vol. 2)"):
            d.key("End")
            d.page.click("#rChNext")
            d.wait_at(want, 1)
        until(lambda: progress(SPLIT) == 3, what="AniList counts three chapters")
        self.assertEqual(d.place(SPLIT)["read"], ["v1:1", "v1:2", "v1:3"])

    def test_tv_remote_reads_and_goes_on(self):
        d = self.device(TV).go("/")
        self.assertTrue(d.page.evaluate("TV.on"))
        d.read(PAGED, 1)
        d.key(*["ArrowRight"] * 7)
        d.wait_at("Ch. 1", 8)
        d.key("ArrowRight")
        d.page.wait_for_selector("#rEnd .primary")
        d.wait("() => document.activeElement?.closest('#rEnd')")   # OK on the remote goes on
        d.key("Enter")
        d.wait_at("Ch. 2", 1)
        d.key("Escape")   # Back
        d.page.wait_for_selector("#v-manga:not([hidden]) #readMain")

    def test_tv_remote_in_a_long_strip(self):
        d = self.device(TV).go(f"/manga/{STRIP}/md/{md_id(STRIP, 1)}?p=11")
        d.wait("() => document.querySelectorAll('#rStrip img:not(.ld)').length > 1")
        d.key(*["ArrowDown"] * 60, wait=30)
        d.wait("() => document.activeElement?.closest('#rEnd')")
        d.key("Enter")
        d.wait("() => document.querySelector('#rCh').textContent === 'Ch. 2'")

    def test_a_long_strip_read_upwards_holds_still_while_pages_arrive(self):
        app.image_delay, pages, size = 0.4, app.pages[STRIP], app.size.get(STRIP)
        self.addCleanup(lambda: (setattr(app, "image_delay", 0.0), app.pages.update({STRIP: pages}), app.size.update({STRIP: size}) if size else app.size.pop(STRIP, None)))
        app.pages[STRIP], app.size[STRIP] = 30, (800, 5000)
        d = self.device().go(f"/manga/{STRIP}/md/{md_id(STRIP, 1)}?p=15")
        d.wait("() => { const i = document.querySelector('#rStrip img[data-i=\"14\"]'); return Boolean(i && i.complete && i.naturalWidth); }")
        d.wait("() => document.querySelector('#rNow').textContent === '15'")
        jumped = d.page.evaluate("""async () => { const s = document.querySelector('#rStrip'); let worst = 0;
            for (let k = 0; k < 40; k++) {
                const el = document.elementFromPoint(195, 420).closest('#rStrip img'), was = el?.getBoundingClientRect().bottom, y = s.scrollTop;
                s.scrollTop = y - 400; const moved = y - s.scrollTop;
                await new Promise(r => setTimeout(r, 40));
                if (el) worst = Math.max(worst, Math.abs(el.getBoundingClientRect().bottom - was - moved)); }
            return Math.round(worst); }""")
        self.assertLess(jumped, 8)

    def test_a_guest_reads_and_sends_nothing(self):
        d = self.device(guest=True).read(PAGED, 1, 8)
        d.tap()
        d.page.wait_for_timeout(2500)
        self.assertEqual([p for _, m, p in app.asked if m == "POST"], [])
        self.assertEqual(app.sent, [])


class TwoDevices(Base):
    def test_a_source_picked_by_hand_is_picked_everywhere(self):
        phone, tv = self.device(), self.device(TV)
        phone.go(f"/manga/{UNMATCHED}")
        phone.page.click("#srcPick [data-src=wc]")
        phone.page.click("#pickList button >> nth=0")
        phone.page.wait_for_selector(".chrow")
        tv.go(f"/manga/{UNMATCHED}")
        tv.page.wait_for_selector(".chrow")
        self.assertEqual(tv.page.locator(".chrow").count(), 3)

    def test_a_pick_can_be_taken_back_everywhere(self):
        phone, tv = self.device(), self.device(TV)
        phone.go(f"/manga/{UNMATCHED}")
        phone.page.click("#srcPick [data-src=wc]")
        phone.page.click("#pickList button >> nth=0")
        phone.page.click("#unpick")
        phone.page.wait_for_selector("#pickList button")
        tv.go(f"/manga/{UNMATCHED}")
        tv.page.wait_for_selector("#pickList button")   # asked again, like before it was picked
        self.assertEqual(tv.page.locator(".chrow").count(), 0)

    def test_a_pick_made_before_picks_were_shared_is_shared_now(self):
        phone, tv = self.device(), self.device(TV)
        phone.go("/library")
        phone.page.evaluate("([id, wc]) => { localStorage.setItem('manga.picks', JSON.stringify({[id]: {wc}})); localStorage.setItem('manga.src', JSON.stringify({[id]: 'wc'})); "
                            "localStorage.removeItem('manga.picks.src'); }", [str(UNMATCHED), fake.UNLISTED_PICK])
        phone.go("/")
        until(lambda: fake.server.picks_of(UNMATCHED) == {"wc": fake.UNLISTED_PICK, "src": "wc"}, what="the pick on the server")
        tv.go(f"/manga/{UNMATCHED}")
        tv.page.wait_for_selector(".chrow")

    def test_the_phone_offline_and_the_tv_disagree(self):
        # The phone reads chapter 1 offline; after that the TV reads chapter 4. The TV's place stands, both chapters count.
        phone, tv = self.device(), self.device(TV)
        phone.save_offline(PAGED)
        phone.ctx.set_offline(True)
        phone.worker_offline(True)
        phone.read(PAGED, 1, 8)
        phone.page.wait_for_timeout(300)
        tv.read(PAGED, 4, 8)
        until(lambda: stored(PAGED).get("ch") == "4" and stored(PAGED)["done"], what="the TV's place")
        phone.ctx.set_offline(False)
        phone.worker_offline(False)
        until(lambda: sorted(stored(PAGED)["read"]) == ["1", "4"], 15, "both chapters on the server")
        self.assertEqual(stored(PAGED)["ch"], "4")
        self.assertEqual([i["ch"] for i in fake.server.HISTORY.get("log")["items"]], ["1", "4"])   # in the order they were read
        phone.wait("k => JSON.parse(localStorage.getItem('manga.library'))[k].ch === '4'", str(PAGED))
        self.assertEqual(progress(PAGED), 4)

    def test_a_tv_left_open_is_told_that_the_phone_read_on(self):
        phone, tv = self.device(), self.device(TV)
        tv.read(PAGED, 1, 3)
        until(lambda: stored(PAGED).get("p") == 3)
        phone.read(PAGED, 2, 5)
        until(lambda: stored(PAGED).get("ch") == "2")
        tv.key("ArrowRight")
        tv.page.wait_for_selector("#toast:not([hidden]) button")
        self.assertIn("Ch. 2, page 5", tv.page.inner_text("#toast"))
        tv.page.click("#toast button")
        tv.wait_at("Ch. 2", 5)

    def test_a_title_removed_offline_is_removed_everywhere(self):
        phone, tv = self.device(), self.device(TV)
        phone.read(PAGED, 1, 3)
        until(lambda: stored(PAGED).get("p") == 3)
        phone.go("/library?s=here").worker()
        tv.go("/")
        tv.page.wait_for_selector("#continueRail .wide")
        phone.go("/").page.wait_for_selector("#continueRail [data-drop]")
        phone.lose()
        phone.page.click("#continueRail [data-drop]")
        phone.page.wait_for_timeout(300)
        phone.back_online()
        until(lambda: stored(PAGED).get("dropped"), 12, "removed on the server")
        tv.go("/")
        tv.wait("k => !(JSON.parse(localStorage.getItem('manga.library')) || {})[k]", str(PAGED))

    def test_the_tv_goes_on_where_the_phone_was(self):
        phone, tv = self.device(), self.device(TV)
        phone.read(PAGED, 2, 5)
        until(lambda: stored(PAGED).get("p") == 5, what="the place on the server")
        tv.go("/")
        tv.page.click("#continueRail .wide")
        tv.shown().wait_at("Ch. 2", 5)


class Offline(Base):
    def finish_offline(self, d, n=1):
        d.save_offline(PAGED)
        d.lose()
        d.read(PAGED, n, 8)
        d.page.wait_for_timeout(300)
        self.assertEqual(progress(PAGED), 0)

    def test_a_chapter_finished_offline_reaches_anilist_when_back(self):
        d = self.device()
        self.finish_offline(d)
        d.back_online()
        until(lambda: progress(PAGED) == 1, 12, "AniList hears of chapter 1")
        self.assertEqual([s["progress"] for s in app.sent], [1])

    def test_it_also_reaches_anilist_after_the_page_was_closed(self):
        d = self.device()
        self.finish_offline(d)
        d.page.close()
        d.back_online()
        d.page = d.open_page()
        d.go("/")
        until(lambda: progress(PAGED) == 1, 12, "AniList hears of chapter 1")

    def test_it_reaches_anilist_without_the_page_being_opened_again(self):
        # The browser tells the service worker that the connection is back (Background Sync).
        d = self.device()
        self.finish_offline(d)
        d.page.wait_for_timeout(500)
        d.page.close()
        d.back_online()
        d.background_sync()
        until(lambda: progress(PAGED) == 1, 12, "AniList hears of chapter 1")
        self.assertEqual(stored(PAGED)["read"], ["1"])

    def test_three_chapters_read_offline_all_count(self):
        d = self.device().save_offline(PAGED)
        d.lose()
        d.read(PAGED, 1, 8)
        d.page.click("#rChNext")
        d.shown().wait_at("Ch. 2", 1)
        d.key("End")
        d.page.click("#rChNext")
        d.shown().wait_at("Ch. 3", 1)
        d.key("End")
        d.page.wait_for_timeout(300)
        d.go("/")          # the site still opens, and knows where it was
        d.page.wait_for_selector("#continueRail .wide")
        d.back_online()
        until(lambda: progress(PAGED) == 3, 12, "AniList at 3")
        until(lambda: stored(PAGED).get("read") == ["1", "2", "3"], what="three chapters on the server")
        self.assertEqual([i["ch"] for i in fake.server.HISTORY.get("log")["items"]], ["1", "2", "3"])

    def test_anilist_down_for_a_while(self):
        d = self.device().read(PAGED, 1, 7)
        app.anilist_up = False
        d.tap()
        d.tap()
        d.wait("() => document.querySelector('#rEnd .al-line')?.textContent.includes('as soon as')")
        app.anilist_up = True
        until(lambda: progress(PAGED) == 1, 15, "AniList hears of chapter 1")

    def test_anilist_down_before_the_title_was_opened(self):
        # Which chapter it is cannot be told then; it is found out later, and the finished chapter still counts.
        d = self.device().go("/library")
        app.anilist_up = False
        d.read(PAGED, 1, 7)
        d.tap()
        d.tap()
        app.anilist_up = True
        d.wait("() => document.querySelector('#rCh').textContent === 'Ch. 1'", seconds=60)
        until(lambda: progress(PAGED) == 1, 20, "AniList hears of chapter 1")
        self.assertEqual(stored(PAGED).get("read"), ["1"])

    def test_progress_set_by_hand_beats_a_chapter_finished_before_it(self):
        phone, pc = self.device(), self.device(PC)
        self.finish_offline(phone, 2)
        app.set_net("up")
        app.entries[PAGED]["progress"] = 5
        pc.go(f"/manga/{PAGED}")
        pc.page.click("#chMark")
        pc.page.click(".chrow >> nth=5")        # chapter 1: down from 5
        until(lambda: progress(PAGED) == 1, what="set by hand")
        phone.ctx.set_offline(False)
        until(lambda: "2" in stored(PAGED).get("read", []), 15, "the phone's chapter on the server")
        phone.page.wait_for_timeout(1000)
        self.assertEqual(progress(PAGED), 1)

    def test_a_saved_chapter_opens_though_the_connection_hangs(self):
        d = self.device().save_offline(PAGED)
        d.go("/")
        d.lose("hang")
        t = time.monotonic()
        d.page.goto(f"{app.base}/manga/{PAGED}/md/{md_id(PAGED, 2)}", wait_until="commit")
        d.shown()
        self.assertLess(time.monotonic() - t, 14)
        d.wait_at("Ch. 2", 1)

    def test_a_slow_answer_does_not_hide_a_new_chapter(self):
        d = self.device().save_offline(PAGED)
        app.chapters[PAGED].append(("1", 7))
        self.addCleanup(app.chapters[PAGED].pop)
        for c in (fake.server.cache, fake.server.chapter_cache, fake.server.list_cache):
            c.data.clear()
        app.slow = {"/api/chapters": 6}
        d.go(f"/manga/{PAGED}")
        d.wait("() => document.querySelectorAll('.chrow').length === 6")   # the saved list, meanwhile
        app.slow = {}
        d.wait("() => document.querySelectorAll('.chrow').length === 7", seconds=25)

    def test_a_saved_chapter_lasts_when_the_connection_goes_half_way(self):
        d = self.device().save_offline(PAGED)
        app.server_shift += 1          # MangaDex hands out another image server from now on
        fake.server.cache.data.clear()
        d.read(PAGED, 1)
        app.images_up = False
        d.lose()
        d.page.wait_for_timeout(200)
        for n in range(2, 9):
            d.key("ArrowRight")
            d.shown().wait_at("Ch. 1", n)

    def test_pages_that_failed_come_back_with_the_connection(self):
        d = self.device().read(PAGED, 1)
        d.lose()
        app.images_up = False
        d.key("End")
        d.page.wait_for_selector("#rPaged img.bad")
        app.images_up = True
        d.back_online()
        d.shown()

    def test_a_save_cut_short_is_not_taken_for_a_saved_chapter(self):
        d = self.device().go(f"/manga/{PAGED}").worker()
        d.page.wait_for_selector(".chrow")
        app.image_delay, app.pages[PAGED] = 0.4, 20
        self.addCleanup(app.pages.update, {PAGED: 8})
        d.page.click("#chSave")
        until(lambda: len(app.image_log) >= 4, what="the first images saved")
        d.lose()
        d.wait("() => document.querySelector('#toast').textContent.includes('Saved 0 of 3')")
        self.assertEqual(d.page.locator(".chrow.saved").count(), 0)
        d.back_online()
        app.image_delay = 0
        seen = len(app.image_log)
        d.page.click("#chSave")
        d.wait("() => document.querySelectorAll('.chrow.saved').length === 3", seconds=30)
        self.assertLess(len(app.image_log) - seen, 60)   # it went on from where it was


if __name__ == "__main__":
    unittest.main()
