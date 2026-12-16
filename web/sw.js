// manga.spherein.space service worker: the page shell and saved chapters work with no connection.
//
// - Pages of the app: from the network, else the last copy of the shell (kept whenever it loads).
// - The JSON a reader needs (title, chapter list, pages, lists, places): from the network, else the copy saved with
//   a chapter or the last answer seen.
// - Page images: a saved copy when there is one, else the network as usual.
// Saving a chapter is asked for by the page ({type: 'save'}); the images are fetched here, straight from the
// source when it allows it (MangaDex@Home), else through this site's /img relay.
const SHELL = 'manga-shell-v1', OFF = 'manga-offline-v1', API = 'manga-api-v1';
const KEEP = new Set([SHELL, OFF, API]);
// What the reader's own requests are matched by (so a saved copy is found whatever else is in the address).
const KEYS = {'/api/pages': ['src', 'cid', 'saver'], '/api/chapters': ['id', 'md', 'wc'], '/api/info': ['id'],
    '/api/reading': [], '/api/lists': [], '/api/places': [], '/api/me': [], '/api/history': []};

function apiKey(url) {
    const u = new URL(url, self.location.origin), names = KEYS[u.pathname];
    if (!names) return null;
    const q = new URLSearchParams();
    for (const n of names) if (u.searchParams.get(n)) q.set(n, u.searchParams.get(n));
    return `${self.location.origin}${u.pathname}?${q}`;
}

self.addEventListener('install', e => {
    e.waitUntil(caches.open(SHELL).then(c => c.addAll(['/', '/tv.js', '/sphere-ui.css', '/sphere-media.css', '/icon.svg', '/manifest.json'])).catch(() => {}).then(() => self.skipWaiting()));
});
self.addEventListener('activate', e => {
    e.waitUntil(caches.keys().then(ks => Promise.all(ks.filter(k => k.startsWith('manga-') && !KEEP.has(k)).map(k => caches.delete(k))))
        .then(() => self.clients.claim()));
});

const ownPage = r => r.ok && !r.redirected && r.url.startsWith(self.location.origin) && (r.headers.get('content-type') || '').startsWith('text/html');

self.addEventListener('fetch', e => {
    const req = e.request;
    if (req.method !== 'GET') return;
    const url = new URL(req.url);
    if (req.mode === 'navigate' && url.origin === self.location.origin) {
        e.respondWith(fetch(req).then(r => {
            if (ownPage(r)) { const copy = r.clone(); caches.open(SHELL).then(c => c.put('/', copy)); }
            return r;
        }).catch(() => caches.open(SHELL).then(c => c.match('/')).then(r => r || Response.error())));
        return;
    }
    if (url.origin === self.location.origin) {
        const key = apiKey(req.url);
        if (key) {
            e.respondWith(fetch(req).then(r => {
                if (r.status >= 500) throw new Error('server');
                // Lists and places are kept as last seen; pages, chapters and titles only when saved for offline.
                if (r.ok && !url.pathname.match(/^\/api\/(pages|chapters|info)$/)) { const copy = r.clone(); caches.open(API).then(c => c.put(key, copy)); }
                return r;
            }).catch(async () => (await caches.match(key)) || new Response(JSON.stringify({error: 'You are offline, and this was not saved.'}),
                {status: 503, headers: {'Content-Type': 'application/json'}})));
            return;
        }
        if (['/tv.js', '/sphere-ui.css', '/sphere-media.css', '/icon.svg', '/manifest.json'].includes(url.pathname)) {
            // Kept fresh like the page itself, so an offline page and its stylesheets come from the same version.
            e.respondWith(fetch(req).then(r => {
                if (r.ok) { const copy = r.clone(); caches.open(SHELL).then(c => c.put(url.pathname, copy)); }
                return r;
            }).catch(() => caches.open(SHELL).then(c => c.match(url.pathname)).then(r => r || Response.error())));
        }
        return;
    }
    if (req.destination === 'image' && url.protocol === 'https:') {
        e.respondWith(caches.open(OFF).then(c => c.match(req.url)).then(r => r || fetch(req)));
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
    const c = await caches.open(OFF);
    // The JSON the reader will ask for, under the keys it is matched by.
    for (const path of job.api) {
        const r = await fetch(path, {credentials: 'same-origin', headers: {Accept: 'application/json'}});
        if (!r.ok) throw new Error((await r.json().catch(() => ({}))).error || 'The chapter could not be saved.');
        await c.put(apiKey(path), r);
    }
    const pages = await (await c.match(apiKey(job.api.find(p => p.startsWith('/api/pages'))))).json();
    let done = 0;
    for (let i = 0; i < pages.pages.length; i += 4) {
        await Promise.all(pages.pages.slice(i, i + 4).map(async u => {
            if (!(await c.match(u))) await c.put(u, await getImage(u));
            done++;
        }));
        report({type: 'progress', cid: job.cid, done, total: pages.pages.length});
    }
    return {pages: pages.pages, total: pages.pages.length};
}
async function dropChapter(job) {
    const c = await caches.open(OFF);
    const hit = await c.match(apiKey(job.pages));
    if (hit) for (const u of (await hit.json()).pages || []) await c.delete(u);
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
