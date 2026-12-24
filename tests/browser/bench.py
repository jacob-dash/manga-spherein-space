"""Measures the reader as a phone sees it: how long a chapter takes to open, a page to turn, how steady a long strip is
and how much memory it takes. Prints one line per figure; run it before and after a change to the reader.

    heavy -n manga "$LOCALAPPDATA/Programs/Python/Python313/python.exe" tests/browser/bench.py [folder of another checkout] [--open]
"""
import statistics
import sys
import time
from pathlib import Path

here = Path(sys.argv[1]).resolve() / "tests" / "browser" if len(sys.argv) > 1 and sys.argv[1] != "--open" else Path(__file__).resolve().parent
sys.path.insert(0, str(here))
import fake  # noqa: E402
import psutil  # noqa: E402
from fake import PAGED, STRIP, md_id  # noqa: E402
from playwright.sync_api import sync_playwright  # noqa: E402

PHONE = {"viewport": {"width": 390, "height": 844}, "device_scale_factor": 2, "is_mobile": True, "has_touch": True}
SHOWN = "() => { const i = document.querySelector('#rPaged img, #rStrip img'); return Boolean(i && i.complete && i.naturalWidth); }"
# Follows every frame: when a page turn was asked for, when the new page was there, and how long nothing was.
TURNS = """() => { window.turns = []; let last = null, blank = 0, asked = 0;
    window.askTurn = () => { asked = performance.now(); blank = 0; };
    const look = () => { const i = document.querySelector('#rPaged img');
        if (i && asked) { const ok = i.complete && i.naturalWidth && !i.classList.contains('ld');
            if (i.alt !== last && ok) { turns.push([performance.now() - asked, blank]); last = i.alt; asked = 0; }
            else if (!ok) blank++; }
        requestAnimationFrame(look); }; look(); }"""


def say(name, value):
    print(f"bench {name}: {value}", flush=True)


def wait(page, js, seconds=30, arg=None):
    end = time.monotonic() + seconds
    while not page.evaluate(js, arg):
        if time.monotonic() > end:
            raise SystemExit(f"not within {seconds} s: {js}")
        page.wait_for_timeout(15)


def memory():
    """Private memory of the browser this script started, all its processes, in MB."""
    total = 0
    for p in psutil.Process().children(recursive=True):
        try:
            if "chrom" in p.name().lower() or "headless" in p.name().lower():
                total += p.memory_info().private
        except psutil.Error:
            pass
    return round(total / 1e6)


def main():
    app = fake.App()
    app.image_cache = "public, max-age=86400"
    with sync_playwright() as play:
        browser = play.chromium.launch(args=app.browser_args())
        try:
            def phone(path):
                ctx = browser.new_context(ignore_https_errors=True, **PHONE)
                page = ctx.new_page()
                page.goto(app.base + path)
                return ctx, page

            # A chapter opened cold (a link): the title, its chapter list and its pages each take a while.
            # Several times, the first not counted: it is mostly the browser starting.
            took = []
            for _ in range(6):
                app.reset()
                app.slow = {"/api/info": 0.6, "/api/chapters": 1.5, "/api/pages": 0.6, "/api/reading": 1.5}
                t = time.monotonic()
                ctx, page = phone(f"/manga/{PAGED}/md/{md_id(PAGED, 1)}")
                wait(page, SHOWN)
                took.append(round(time.monotonic() - t, 2))
                ctx.close()
            say("cold open, s (median, each)", (statistics.median(took[1:]), took))
            if "--open" in sys.argv:
                return

            # The next chapter right after one was finished: AniList is asked for the list again meanwhile.
            app.reset()
            app.slow = {"/api/reading": 3.0}
            ctx, page = phone(f"/manga/{PAGED}/md/{md_id(PAGED, 1)}?p=7")
            wait(page, SHOWN)
            page.click("#rNext")
            page.wait_for_timeout(900)
            t = time.monotonic()
            page.click("#rChNext")
            wait(page, "() => { const i = document.querySelector('#rPaged img'); return document.querySelector('#rCh').textContent === 'Ch. 2' && i && i.complete && i.naturalWidth > 0; }")
            say("next chapter after finishing one, s", round(time.monotonic() - t, 2))
            ctx.close()

            # Turning pages that were loaded ahead.
            app.reset()
            app.image_delay = 0.15
            app.pages[PAGED] = 20
            ctx, page = phone(f"/manga/{PAGED}/md/{md_id(PAGED, 1)}")
            wait(page, SHOWN)
            page.evaluate(TURNS)
            for _ in range(12):
                page.wait_for_timeout(500)
                page.evaluate("() => { askTurn(); document.querySelector('#rNext').click(); }")
            page.wait_for_timeout(500)
            turns = page.evaluate("turns")
            say("page turn, ms (median, worst)", (round(statistics.median(x[0] for x in turns)), round(max(x[0] for x in turns))))
            say("frames with no page while turning (median, worst)", (statistics.median(x[1] for x in turns), max(x[1] for x in turns)))
            ctx.close()
            app.pages[PAGED] = 8

            # A long strip: opened in the middle, does it stay on the page it was opened at?
            app.reset()
            app.image_delay = 0.2
            app.pages[STRIP], app.size[STRIP] = 60, (800, 5000)
            ctx, page = phone(f"/manga/{STRIP}/md/{md_id(STRIP, 1)}?p=20")
            wait(page, "() => { const i = document.querySelector('#rStrip img[data-i=\"19\"]'); return Boolean(i && i.complete && i.naturalWidth); }")
            page.wait_for_timeout(1500)
            say("strip opened at page 20 shows page", page.inner_text("#rNow"))
            # Reading back up: what is on screen must not jump when a page above it arrives.
            jumps = page.evaluate("""async () => { const s = document.querySelector('#rStrip'); let worst = 0, sum = 0;
                for (let k = 0; k < 60; k++) {
                    const el = document.elementFromPoint(195, 420).closest('img'), a = el ? el.getBoundingClientRect().top : null, y = s.scrollTop;
                    s.scrollTop = y - 250; const moved = y - s.scrollTop;
                    await new Promise(r => setTimeout(r, 60));
                    if (el) { const d = Math.abs(el.getBoundingClientRect().top - a - moved); worst = Math.max(worst, d); sum += d; } }
                return [Math.round(worst), Math.round(sum)]; }""")
            say("strip read upwards, px jumped (worst, total)", tuple(jumps))
            ctx.close()

            # Memory: a whole long strip read through.
            app.image_delay = 0.0
            ctx, page = phone("/library")
            page.wait_for_timeout(1000)
            before = memory()
            page.goto(f"{app.base}/manga/{STRIP}/md/{md_id(STRIP, 1)}")
            wait(page, SHOWN)
            peak = 0
            for k in range(60):
                page.evaluate("k => { const s = document.querySelector('#rStrip'), i = s.querySelector(`img[data-i=\"${k}\"]`); s.scrollTop = i.offsetTop; }", k)
                page.wait_for_timeout(250)
                if k % 10 == 9:
                    peak = max(peak, memory())
            say("strip of 60 pages (800x5000) read through: images still loaded", page.evaluate(
                "() => [...document.querySelectorAll('#rStrip img')].filter(i => i.getAttribute('src')).length"))
            say("memory, MB (before, peak)", (before, peak))
            ctx.close()

            # What one page turn costs with a big library kept on the phone.
            app.reset()
            app.pages[PAGED] = 20
            ctx, page = phone("/library")
            page.evaluate("""() => { const all = {}; for (let i = 1; i <= 150; i++) all[1000 + i] = {id: 1000 + i, title: 'T' + i, cover: 'https://pages.test/x.jpg', src: 'md',
                cid: 'c', ch: '3', n: 3, p: 1, total: 9, updated: i, synced: i, read: Array.from({length: 400}, (_, k) => String(k))}; localStorage.setItem('manga.library', JSON.stringify(all)); }""")
            page.goto(f"{app.base}/manga/{PAGED}/md/{md_id(PAGED, 1)}")
            wait(page, SHOWN)
            page.wait_for_timeout(500)
            cost = page.evaluate("""async () => { const out = []; for (let i = 0; i < 12; i++) { const t = performance.now(); document.querySelector('#rNext').click(); out.push(performance.now() - t); await new Promise(r => setTimeout(r, 120)); } return out; }""")
            say("page turn's own work, ms (median, worst; 150 titles kept)", (round(statistics.median(cost), 1), round(max(cost), 1)))
            ctx.close()
        finally:
            browser.close()
            app.close()


if __name__ == "__main__":
    main()
