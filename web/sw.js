// manga.spherein.space service worker: the page shell and saved chapters work with no connection, or a bad one.
//
// - Pages of the app and their files: from the network, else the last copy (kept whenever it loads).
// - The JSON a reader needs (title, chapter list, lists, who is reading): from the network, else the copy saved with
//   a chapter or the last answer seen. A connection that hangs counts as none after a few seconds.
// - A chapter saved for offline: its pages list and images from the saved copy first, online too.
// Saving a chapter is asked for by the page ({type: 'save'}); the images are fetched here, straight from the
// source when it allows it (MangaDex@Home), else through this site's /img relay.
// - Reports the page could not send (web/index.html, "reports to the server") are sent from here once the connection
//   is back, also with the page closed, where the browser has Background Sync.
const SHELL = 'manga-shell-v1', OFF = 'manga-offline-v1', API = 'manga-api-v1', OUTBOX = 'manga-outbox-v1';
const KEEP = new Set([SHELL, OFF, API, OUTBOX]);
const FILES = ['/tv.js', '/sphere-ui.css', '/sphere-media.css', '/icon.svg', '/manifest.json'];
const PATIENCE = 4000;   // a saved copy is shown when the network has not answered by then
// What the reader's own requests are matched by (so a saved copy is found whatever else is in the address).
// /api/places is not here: the page keeps the places itself, and an old copy would look like the server's word.
const KEYS = {'/api/pages': ['src', 'cid', 'saver'], '/api/chapters': ['id'], '/api/info': ['id'],
    '/api/reading': [], '/api/lists': [], '/api/me': [], '/api/history': []};

function apiKey(url) {
    const u = new URL(url, self.location.origin), names = KEYS[u.pathname];
    if (!names) return null;
    const q = new URLSearchParams();
    for (const n of names) if (u.searchParams.get(n)) q.set(n, u.searchParams.get(n));
    return `${self.location.origin}${u.pathname}?${q}`;
}
// MangaDex@Home gives another server each time; the picture is the same one. Saved copies go by what does not change.
function imageKey(url) {
    const m = /\/(?:data|data-saver)\/[0-9a-f]{32}\/[^/?]+$/.exec(url);
    return m ? 'https://mangadex.saved' + m[0] : url;
}

self.addEventListener('install', e => {
    e.waitUntil(caches.open(SHELL).then(c => c.addAll(['/', ...FILES])).catch(() => {}).then(() => self.skipWaiting()));
});
self.addEventListener('activate', e => {
    e.waitUntil(caches.keys().then(ks => Promise.all(ks.filter(k => k.startsWith('manga-') && !KEEP.has(k)).map(k => caches.delete(k))))
        .then(() => self.clients.claim()));
});

const ownPage = r => r.ok && !r.redirected && r.url.startsWith(self.location.origin) && (r.headers.get('content-type') || '').startsWith('text/html');

// The network's answer, or `saved()` when that fails or takes too long. Rejects only with neither.
function live(e, saved, take, patience = PATIENCE) {
    const net = fetch(e.request).then(async r => {
        if (r.status >= 500 && await saved()) throw new Error('server');
        take?.(r);
        return r;
    });
    e.waitUntil(net.catch(() => {}));   // a late answer is still kept for the next time
    return new Promise((ok, no) => {
        const copy = () => saved().then(r => { if (r) ok(r); return r; });
        const timer = setTimeout(copy, patience);
        net.then(ok, err => copy().then(r => r || no(err))).finally(() => clearTimeout(timer));
    });
}
async function savedApi(key) {
    const hit = await caches.match(key);
    if (hit || !key.includes('/api/chapters?')) return hit;
    const c = await caches.open(OFF);   // saved before 2026-12-25: with the picked titles in its key
    const old = (await c.keys()).find(r => r.url.startsWith(key + '&'));
    return old && c.match(old);
}

// The page is told that it got a saved copy: it asks again soon (web/index.html, freshen).
function marked(r) {
    const headers = new Headers(r.headers);
    headers.set('X-Saved-Copy', '1');
    return new Response(r.body, {status: r.status, headers});
}
// A title or chapter list kept with a saved chapter follows the newest answer, unless a source failed in that one.
async function renew(key, r) {
    const c = await caches.open(OFF);
    if (!(await c.match(key))) return;
    const d = await r.clone().json();
    if (!Object.values(d.sources || {}).some(s => s.error)) await c.put(key, r);
}

self.addEventListener('fetch', e => {
    const req = e.request;
    if (req.method !== 'GET') return;
    const url = new URL(req.url), own = url.origin === self.location.origin;
    if (req.mode === 'navigate' && own) {
        const take = r => { if (ownPage(r)) { const copy = r.clone(); e.waitUntil(caches.open(SHELL).then(c => c.put('/', copy))); } };
        e.respondWith(live(e, () => caches.open(SHELL).then(c => c.match('/')), take).catch(() => Response.error()));
        return;
    }
    if (own) {
        const key = apiKey(req.url), again = url.searchParams.get('refresh') === '1';
        if (key) {
            // Lists are kept as last seen; pages, chapters and titles only when saved for offline.
            const take = r => {
                if (!r.ok) return;
                const copy = r.clone();
                if (!url.pathname.match(/^\/api\/(pages|chapters|info)$/)) e.waitUntil(caches.open(API).then(c => c.put(key, copy)));
                else if (url.pathname !== '/api/pages') e.waitUntil(renew(key, copy).catch(() => {}));
            };
            const get = () => live(e, () => savedApi(key).then(r => r && marked(r)), take, again ? 30_000 : PATIENCE)
                .catch(() => new Response(JSON.stringify({error: 'You are offline, and this was not saved.'}), {status: 503, headers: {'Content-Type': 'application/json'}}));
            e.respondWith(url.pathname === '/api/pages' && !again ? savedApi(key).then(r => r || get()) : get());
            return;
        }
        if (FILES.includes(url.pathname)) {
            // Kept fresh like the page itself, so an offline page and its stylesheets come from the same version.
            const take = r => { if (r.ok) { const copy = r.clone(); e.waitUntil(caches.open(SHELL).then(c => c.put(url.pathname, copy))); } };
            e.respondWith(live(e, () => caches.open(SHELL).then(c => c.match(url.pathname)), take).catch(() => Response.error()));
        }
        return;
    }
    if (req.destination === 'image' && url.protocol === 'https:') {
        e.respondWith(caches.open(OFF).then(async c => (await c.match(imageKey(req.url))) || c.match(req.url)).then(r => r || fetch(req)));
    }
});

// ---- saving chapters ----
async function getImage(url) {
    try {
        const r = await fetch(url, {mode: 'cors', credentials: 'omit', referrerPolicy: 'no-referrer'});
        if (r.ok) return r;
    } catch {}
    const r = await fetch('/img?u=' + encodeURIComponent(url), {credentials: 'same-origin'});
    if (!r.ok) throw new Error('image ' + r.status);
    return r;
}
async function saveChapter(job, report) {
    const c = await caches.open(OFF), answers = [];
    // The JSON the reader will ask for, under the keys it is matched by.
    for (const path of job.api) {
        const r = await fetch(path, {credentials: 'same-origin', headers: {Accept: 'application/json'}});
        if (!r.ok) throw new Error((await r.json().catch(() => ({}))).error || 'The chapter could not be saved.');
        answers.push([apiKey(path), r]);
    }
    const pages = await answers.find(([k]) => k.includes('/api/pages?'))[1].clone().json();
    let done = 0;
    for (let i = 0; i < pages.pages.length; i += 4) {
        await Promise.all(pages.pages.slice(i, i + 4).map(async u => {
            if (!(await c.match(imageKey(u)))) await c.put(imageKey(u), await getImage(u));   // one cut short goes on from here
            done++;
        }));
        report({type: 'progress', cid: job.cid, done, total: pages.pages.length});
    }
    // Last: a chapter whose images are not all here must not pass for a saved one.
    for (const [key, r] of answers) await c.put(key, r);
    return {pages: pages.pages, total: pages.pages.length};
}
async function dropChapter(job) {
    const c = await caches.open(OFF);
    const hit = await c.match(apiKey(job.pages));
    if (hit) for (const u of (await hit.json()).pages || []) { await c.delete(imageKey(u)); await c.delete(u); }
    await c.delete(apiKey(job.pages));
}
self.addEventListener('message', e => {
    const m = e.data || {}, port = e.ports[0];
    if (!port) return;
    const report = x => port.postMessage(x);
    const work = m.type === 'save' ? saveChapter(m.job, report).then(r => report({type: 'saved', cid: m.job.cid, ...r}))
        : m.type === 'drop' ? Promise.all((m.jobs || []).map(dropChapter)).then(() => report({type: 'dropped'}))
        : m.type === 'dropAll' ? caches.delete(OFF).then(() => report({type: 'dropped'}))
        : null;
    if (work) e.waitUntil(work.catch(err => report({type: 'failed', cid: m.job?.cid, error: String(err.message || err)})));
});

// ---- reports left behind by a page that was closed ----
async function sendLate() {
    const c = await caches.open(OUTBOX), hit = await c.match('/outbox');
    if (!hit) return;
    const left = [];
    for (const q of await hit.json()) {
        try {
            const r = await fetch(q.url, {method: 'POST', credentials: 'same-origin', headers: {Accept: 'application/json', 'Content-Type': 'application/json'},
                body: JSON.stringify({...q.body, clock: Date.now()})});
            const ours = !r.redirected && (r.headers.get('content-type') || '').includes('json');
            // The same as Rules.verdict in web/index.html. (A place is also still `dirty` there, and is sent again by the page.)
            const missing = r.status === 404 && (await r.json().catch(() => ({}))).error === 'Not found';
            if (!ours || missing || r.status >= 500 || [401, 403, 408, 409, 425, 429].includes(r.status)) left.push(q);
        } catch { left.push(q); }
    }
    if (!left.length) { await c.delete('/outbox'); return; }
    await c.put('/outbox', new Response(JSON.stringify(left)));
    throw new Error('later');   // the browser tries again, later and later
}
self.addEventListener('sync', e => { if (e.tag === 'manga-outbox') e.waitUntil(sendLate()); });
