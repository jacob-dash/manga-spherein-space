// Generated from auth-spherein-space/clients/tv.js. Do not edit in place: change the canonical file and run npm run clients:sync there.
/* tv.js — shared TV / remote-control support for the spherein.space apps.
 *
 * Load it synchronously in <head> (before CSS-dependent paint):  <script src="/tv.js"></script>
 *
 * - Turns TV mode on for TV browsers (Tizen, webOS, Android/Google TV, Fire TV, ...) by user agent; there is
 *   no setting. ?tv=1 / ?tv=0 forces it on/off for one page load (for testing).
 * - In TV mode: adds class "tv" to <html>, asks small-viewport TV browsers for a 1920-wide page, a strong focus ring, arrow-key spatial navigation between every
 *   focusable thing, Back button (Escape / Backspace / Tizen 10009 / webOS 461) -> closes open dialog or goes back,
 *   media keys (play/pause/ff/rw/stop) -> the visible <video>.
 *
 * Hooks for the app:
 *   - [data-tv-autofocus]   element focused first on page load / view change (window.TV.focusFirst()).
 *   - window.TV.noAutoFocus = true   the app places the first focus itself.
 *   - [data-tv-skip]        never a navigation target (and nothing inside it).
 *   - [data-tv-focus]       make a non-focusable element a target (gets tabindex=0 automatically).
 *   - Modals: dialog[open], [aria-modal="true"], .tv-modal (visible) trap navigation; Back clicks the modal's
 *     [data-tv-close] if present, otherwise dispatches Escape on it.
 *   - window event "tv-back" (cancelable): call preventDefault() to handle Back yourself.
 *   - CSS: use html.tv selectors; --tv-ring sets the focus ring colour.
 *   - The base CSS goes in as a constructed stylesheet (allowed by a strict CSP); only browsers without
 *     constructable sheets fall back to a <style> element, which such a CSP blocks.
 */
(function () {
  'use strict';
  var UA = /SMART-TV|SmartTV|Tizen|Web0S|webOS|NetCast|BRAVIA|HbbTV|Viera|VIDAA|AFT[A-Z]|SphereTV|Android TV|GoogleTV|Google TV|CrKey|Roku|Xbox|PlayStation|Nintendo|AppleTV|TV Safari/i;
  // Always automatic: on in TV browsers, off elsewhere. ?tv=1 / ?tv=0 overrides it for that page load only (testing).
  try { localStorage.removeItem('tv-mode'); } catch (e) { /* an old saved setting from the removed switch */ }
  var q = null;
  try { q = new URLSearchParams(location.search).get('tv'); } catch (e) {}
  var on = q === '1' || (q !== '0' && UA.test(navigator.userAgent || ''));

  var TV = window.TV = {
    on: on,
    focusFirst: function () {},
    move: function () { return false; }
  };
  if (!on) return;

  var root = document.documentElement;
  root.classList.add('tv');

  // TV pages are laid out for a screen about 1920 wide. Android-based TV browsers (Fire TV's Silk, WebView
  // wrappers) report a small viewport instead (960x540 at 2x), where the phone layout would show; ask for the
  // TV width. A browser that ignores the viewport tag keeps its size, so the page's CSS must still cope.
  var DESIGN_WIDTH = 1920;
  try {
    if (window.top === window && innerWidth < 1500 && innerWidth > innerHeight) {
      var vp = document.querySelector('meta[name="viewport"]');
      if (!vp) { vp = document.createElement('meta'); vp.name = 'viewport'; (document.head || root).appendChild(vp); }
      vp.setAttribute('content', 'width=' + DESIGN_WIDTH);
    }
  } catch (e) { /* a frame from elsewhere: leave the viewport alone */ }

  var css = ''
    + 'html.tv{--tv-ring:#fff;-webkit-text-size-adjust:100%;text-size-adjust:100%}'
    + 'html.tv *:focus{outline:none}'
    + 'html.tv *:focus-visible,html.tv .tv-focus{outline:4px solid var(--tv-ring)!important;outline-offset:3px!important;'
    + 'box-shadow:0 0 0 8px rgba(0,0,0,.55)!important}'
    // Lift the ring above neighbours, at zero specificity so an element's own position (absolute/fixed close
    // buttons, map markers, panels) always wins; own rule so browsers without :where() still get the ring.
    + ':where(html.tv) :where(:focus-visible,.tv-focus){position:relative;z-index:5}'
    + 'html.tv *{scroll-margin:80px 64px}'
    + 'html.tv ::-webkit-scrollbar{width:0;height:0}';
  // A constructed sheet first: a strict Content-Security-Policy (style-src without 'unsafe-inline') blocks an
  // injected <style> element, but not CSSOM. Older TV browsers without constructable sheets get the <style>.
  var adopted = false;
  try {
    var sheet = new CSSStyleSheet();
    sheet.replaceSync(css);
    document.adoptedStyleSheets = document.adoptedStyleSheets.concat([sheet]);
    adopted = true;
  } catch (e) { /* not supported */ }
  if (!adopted) {
    var st = document.createElement('style');
    st.id = 'tv-base-css';
    st.textContent = css;
    (document.head || root).appendChild(st);
  }

  var FOCUSABLE = 'a[href],button,iframe,input:not([type=hidden]),select,textarea,summary,video[controls],[tabindex],[contenteditable=""],[contenteditable=true],[data-tv-focus]';

  function visible(el) {
    if (el.disabled || el.getAttribute('tabindex') === '-1' || el.closest('[data-tv-skip],[inert],[hidden],[aria-hidden="true"]')) return false;
    // inside a closed <details> only its <summary> counts (Chromium still gives the hidden rest a size)
    var shut = el.closest('details:not([open])');
    if (shut) { var sm = shut.querySelector('summary'); if (!sm || !sm.contains(el)) return false; }
    var r = el.getBoundingClientRect();
    if (r.width < 2 || r.height < 2) return false;
    var cs = getComputedStyle(el);
    if (cs.visibility === 'hidden' || cs.pointerEvents === 'none' || +cs.opacity === 0) return false;
    // clipped away by every scroll ancestor is fine (rails scroll), but display:none parents give 0 rects already
    return true;
  }

  function scope() {
    var mods = document.querySelectorAll('dialog[open],[aria-modal="true"],.tv-modal');
    for (var i = mods.length - 1; i >= 0; i--) {
      var m = mods[i], r = m.getBoundingClientRect();
      if (r.width > 0 && r.height > 0 && getComputedStyle(m).visibility !== 'hidden') return m;
    }
    return document;
  }

  function candidates() {
    var s = scope(), out = [];
    var list = s.querySelectorAll(FOCUSABLE);
    for (var i = 0; i < list.length; i++) {
      var el = list[i];
      if (el.hasAttribute('data-tv-focus') && !el.hasAttribute('tabindex')) el.tabIndex = 0;
      if (visible(el)) out.push(el);
    }
    return out;
  }

  function inViewport(r) {
    return r.bottom > 0 && r.top < innerHeight && r.right > 0 && r.left < innerWidth;
  }

  TV.focusFirst = function () {
    var s = scope();
    var el = null, af = s.querySelectorAll('[data-tv-autofocus]');
    for (var j = 0; j < af.length && !el; j++) if (visible(af[j])) el = af[j];
    if (!el) {
      var c = candidates();
      el = null;
      for (var i = 0; i < c.length; i++) if (inViewport(c[i].getBoundingClientRect())) { el = c[i]; break; }
      el = el || c[0];
    }
    if (el) focus(el);
  };

  function focus(el) {
    if (el.tagName === 'IFRAME') return enterFrame(el);
    el.focus({ preventScroll: true });
    try { el.scrollIntoView({ block: 'nearest', inline: 'nearest', behavior: 'smooth' }); }
    catch (e) { el.scrollIntoView(false); }
  }

  // The nearest ancestor that clips el out of sight (a scrolled rail/carousel), or null if el can be seen.
  function clipper(el) {
    var r = el.getBoundingClientRect();
    for (var p = el.parentElement; p && p !== document.body; p = p.parentElement) {
      var cs = getComputedStyle(p);
      if (cs.overflowX === 'visible' && cs.overflowY === 'visible') continue;
      var c = p.getBoundingClientRect();
      if (r.right <= c.left + 1 || r.left >= c.right - 1 || r.bottom <= c.top + 1 || r.top >= c.bottom - 1) return p;
    }
    return null;
  }

  // Inside a fixed bar (a header that stays put while the page scrolls)?
  function pinned(el) {
    for (var p = el; p && p !== document.body; p = p.parentElement) {
      var pos = getComputedStyle(p).position;
      if (pos === 'fixed') return true;
      if (pos === 'sticky' && (p.tagName === 'HEADER' || p.tagName === 'NAV' || p.getAttribute('role') === 'banner')) return true;
    }
    return false;
  }

  // Score candidates in a direction: must lie beyond the current element's edge; prefer overlap on the
  // cross axis, then nearest along the axis, then nearest across it.
  function best(from, dir) {
    var a = from.getBoundingClientRect(), c = candidates(), win = null, winScore = Infinity, fromPinned = pinned(from);
    var ax = (a.left + a.right) / 2, ay = (a.top + a.bottom) / 2;
    for (var i = 0; i < c.length; i++) {
      var el = c[i];
      if (el === from || el.contains(from) || from.contains(el)) continue;
      // something scrolled out of sight inside a rail is only reached from within that rail
      var clip = clipper(el);
      if (clip && !clip.contains(from)) continue;
      var b = el.getBoundingClientRect(), bx = (b.left + b.right) / 2, by = (b.top + b.bottom) / 2, main, cross, overlap;
      if (dir === 'left' || dir === 'right') {
        main = dir === 'right' ? b.left - a.right : a.left - b.right;
        if ((dir === 'right' ? bx <= ax : bx >= ax) || main < -a.width / 2) continue;
        overlap = Math.min(a.bottom, b.bottom) - Math.max(a.top, b.top);
        cross = Math.abs(by - ay);
      } else {
        main = dir === 'down' ? b.top - a.bottom : a.top - b.bottom;
        if ((dir === 'down' ? by <= ay : by >= ay) || main < -a.height / 2) continue;
        overlap = Math.min(a.right, b.right) - Math.max(a.left, b.left);
        cross = Math.abs(bx - ax);
        // moving vertically, prefer what's left-aligned with us over far-off things
        cross = Math.min(cross, Math.abs(b.left - a.left));
      }
      // going up/down, the next row wins over something far off to the side
      var score = Math.max(main, 0) + (overlap > 0 ? 0 : 1) * 1000
        + cross * (overlap > 0 ? 0.3 : (dir === 'up' || dir === 'down') ? 0.5 : 2);
      // from the page, a fixed header is the last stop going up/down (reached once the page is at its top)
      if (!fromPinned && (dir === 'up' || dir === 'down') && pinned(el)) score += 100000;
      if (score < winScore) { winScore = score; win = el; }
    }
    return win;
  }

  // Same-origin frames that load tv.js too (e.g. a video player) are entered and left with the arrows.
  function frameTV(f) { try { return f.contentWindow.TV && f.contentWindow.TV.on ? f.contentWindow.TV : null; } catch (e) { return null; } }
  function enterFrame(f) {
    try { f.scrollIntoView({ block: 'nearest', behavior: 'smooth' }); } catch (e) {}
    f.focus({ preventScroll: true });
    var t = frameTV(f);
    if (t) { try { f.contentWindow.focus(); } catch (e) {} t.focusFirst(); }
  }
  var parentTV = null;
  try { if (window.frameElement && parent.TV && parent.TV.on) parentTV = parent.TV; } catch (e) {}
  TV.moveFrom = function (el, dir) {
    var next = best(el, dir);
    if (next) { focus(next); return true; }
    return false;
  };

  TV.move = function (dir) {
    var cur = document.activeElement;
    if (!cur || cur === document.body || cur === root || !visible(cur) || !scope().contains(cur)) { TV.focusFirst(); return true; }
    var next = best(cur, dir);
    if (next) { focus(next); return true; }
    if (parentTV) { // at the frame's edge: continue in the page around it
      if (cur.blur) cur.blur();
      try { parent.focus(); } catch (e) {}
      if (parentTV.moveFrom(window.frameElement, dir)) return true;
      try { window.focus(); cur.focus({ preventScroll: true }); } catch (e) {}
      return false;
    }
    // nothing further that way: scroll the page so off-screen content comes into reach
    var dy = dir === 'down' ? 1 : dir === 'up' ? -1 : 0;
    if (dy) { scrollBy({ top: dy * innerHeight * 0.6, behavior: 'smooth' }); return true; }
    return false;
  };

  function textEntry(el) {
    if (!el) return false;
    if (el.isContentEditable) return true;
    if (el.tagName === 'TEXTAREA') return true;
    if (el.tagName === 'INPUT') return !/^(button|submit|reset|checkbox|radio|range|color|file|image)$/i.test(el.type);
    return false;
  }

  function video(doc) {
    doc = doc || document;
    var vs = doc.querySelectorAll('video');
    for (var i = 0; i < vs.length; i++) { var r = vs[i].getBoundingClientRect(); if (r.width > 0 && r.height > 0) return vs[i]; }
    var fs = doc.querySelectorAll('iframe');
    for (var j = 0; j < fs.length; j++) {
      var d = null; try { d = fs[j].contentDocument; } catch (e) {}
      var v = d && video(d); if (v) return v;
    }
    return null;
  }

  var synthetic = false;
  function back() {
    if (document.fullscreenElement && document.exitFullscreen) { document.exitFullscreen(); return; }
    var ev = new CustomEvent('tv-back', { cancelable: true });
    if (!window.dispatchEvent(ev)) return;
    var s = scope();
    if (s !== document) {
      var close = s.querySelector('[data-tv-close]');
      if (close) { close.click(); return; }
      if (s.tagName === 'DIALOG' && s.close) { s.close(); return; }
      // Not seen by our own keydown listener: once the app has closed the modal, scope() is the page
      // again and that Escape would count as a second Back (history.back() off the app).
      synthetic = true;
      try { s.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', code: 'Escape', keyCode: 27, bubbles: true, cancelable: true })); }
      finally { synthetic = false; }
      return;
    }
    if (parentTV) { // inside a frame: hand Back to the page
      var a = document.activeElement;
      if (a && a !== document.body && a.blur) a.blur();
      try { parent.focus(); window.frameElement.focus(); } catch (e) {}
      parentTV.back();
      return;
    }
    if (history.length > 1) history.back();
  }
  TV.back = back;

  var DIRS = { ArrowLeft: 'left', ArrowRight: 'right', ArrowUp: 'up', ArrowDown: 'down', Left: 'left', Right: 'right', Up: 'up', Down: 'down' };
  var CODES = { 37: 'left', 38: 'up', 39: 'right', 40: 'down' };

  window.addEventListener('keydown', function (e) {
    if (synthetic || e.defaultPrevented || e.altKey || e.ctrlKey || e.metaKey) return;
    var el = document.activeElement, k = e.key, dir = DIRS[k] || CODES[e.keyCode];

    if (dir) {
      if (textEntry(el)) {
        // let the caret move inside text; leave the field only at its ends or with up/down
        if (dir === 'left' || dir === 'right') {
          var len = (el.value || '').length, pos = el.selectionStart;
          if (pos == null || (dir === 'left' && pos > 0) || (dir === 'right' && pos < len)) return;
        } else if (el.tagName === 'TEXTAREA') return;
      }
      // a closed <select> doesn't keep up/down (Chromium would change its value on every press): OK opens it
      if (el && el.type === 'range' && (dir === 'left' || dir === 'right')) return;
      if (el && el.tagName === 'VIDEO' && (dir === 'left' || dir === 'right')) {
        el.currentTime = Math.max(0, el.currentTime + (dir === 'right' ? 10 : -10)); e.preventDefault(); return;
      }
      if (TV.move(dir)) e.preventDefault();
      return;
    }

    // A remote's OK is Enter, which does not toggle a checkbox or radio by itself (Space does).
    if (k === 'Enter' && el && el.tagName === 'INPUT' && /^(checkbox|radio)$/i.test(el.type)) { el.click(); e.preventDefault(); return; }
    if (k === 'Enter' && el && (el.tagName === 'SELECT' || (el.tagName === 'INPUT' && /^(date|time|datetime-local|month|week|color)$/.test(el.type))) && el.showPicker) {
      try { el.showPicker(); e.preventDefault(); } catch (err) {}
      return;
    }
    if (k === 'Enter' && el && el !== document.body && !/^(A|BUTTON|INPUT|SELECT|TEXTAREA|SUMMARY)$/.test(el.tagName)) {
      if (el.tagName === 'VIDEO') { el.paused ? el.play() : el.pause(); e.preventDefault(); return; }
      el.click(); e.preventDefault(); return;
    }

    var isBack = e.keyCode === 10009 || e.keyCode === 461 || k === 'BrowserBack' || k === 'GoBack' || k === 'Back'
      || (k === 'Backspace' && !textEntry(el)) || (k === 'Escape' && !textEntry(el));
    if (isBack) {
      if (k === 'Escape' && scope() !== document) return; // the app's own Escape handling closes its modal
      e.preventDefault(); back(); return;
    }
    if ((k === 'Escape' || e.keyCode === 10009 || e.keyCode === 461) && textEntry(el)) { el.blur(); TV.focusFirst(); e.preventDefault(); return; }

    var v = video();
    if (!v) return;
    if (k === 'MediaPlayPause' || e.keyCode === 179 || e.keyCode === 10252) { v.paused ? v.play() : v.pause(); e.preventDefault(); }
    else if (k === 'MediaPlay' || e.keyCode === 415) { v.play(); e.preventDefault(); }
    else if (k === 'MediaPause' || e.keyCode === 19) { v.pause(); e.preventDefault(); }
    else if (k === 'MediaStop' || e.keyCode === 413) { v.pause(); e.preventDefault(); }
    else if (k === 'MediaFastForward' || e.keyCode === 417 || k === 'MediaTrackNext') { v.currentTime += 10; e.preventDefault(); }
    else if (k === 'MediaRewind' || e.keyCode === 412 || k === 'MediaTrackPrevious') { v.currentTime = Math.max(0, v.currentTime - 10); e.preventDefault(); }
  }, false);

  // When the page redraws the focused element (a list re-rendered with fresh data), focus falls to <body>;
  // put it back on the element that replaced it (same id, or same link), else on the first thing.
  var last = null;
  document.addEventListener('focusin', function (e) { last = e.target; }, true);
  setInterval(function () {
    var a = document.activeElement;
    if ((a && a !== document.body) || !last || last.isConnected) return;
    var m = null, href = last.getAttribute && last.getAttribute('href');
    if (last.id) m = document.getElementById(last.id);
    if (!m && href) {
      var same = scope().querySelectorAll(last.tagName + '[href]');
      for (var i = 0; i < same.length && !m; i++) if (same[i].getAttribute('href') === href && visible(same[i])) m = same[i];
    }
    last = null;
    if (m && visible(m)) m.focus({ preventScroll: true }); else TV.focusFirst();
  }, 400);

  function start() { if (!TV.noAutoFocus && (!document.activeElement || document.activeElement === document.body)) TV.focusFirst(); }
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', function () { setTimeout(start, 300); });
  else setTimeout(start, 300);
})();
