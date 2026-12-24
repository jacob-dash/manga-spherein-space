// The page's own rules (the script block with id "rules" in web/index.html), run in node:
//     node --test tests/rules.test.mjs
import {test} from 'node:test';
import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';

const html = readFileSync(new URL('../web/index.html', import.meta.url), 'utf8');
const Rules = new Function(html.match(/<script id="rules">([\s\S]*?)<\/script>/)[1] + '; return Rules;')();

const plain = (...ns) => ns.map(n => ({id: 'c' + n, n, vol: ''}));
// Two volumes of three chapters, as server.py sends them; the old list showed volume 2's.
const split = [1, 2].flatMap(v => [1, 2, 3].map(n => ({id: `v${v}c${n}`, n, vol: String(v), key: `v${v}:${n}`, abs: (v - 1) * 3 + n, ...(v === 2 ? {old: String(n)} : {})})));

test('numbers that go on: labels, marks and picking up are as they always were', () => {
    const list = plain(1, 2, 2.5, 3, 4);
    assert.deepEqual(list.map(Rules.mark), ['1', '2', '2.5', '3', '4']);
    assert.equal(Rules.pickUp(list, 'md').first, true);
    assert.equal(Rules.pickUp(list, 'md', {src: 'md', cid: 'c2', p: 7, done: false}).resume, 7);
    assert.equal(Rules.pickUp(list, 'md', {src: 'md', cid: 'c2', n: 2, done: true, read: ['1', '2']}).c.id, 'c3');
    assert.equal(Rules.pickUp(list, 'md', {src: 'wc', cid: 'x', n: 3, done: true, read: ['3']}).c.id, 'c4');
    assert.equal(Rules.pickUp(list, 'md', {}, 4), null);
});

test('after a chapter with no number comes the next one in the list', () => {
    const list = [{id: 'p1', n: null, title: 'Prologue 1'}, {id: 'p2', n: null, title: 'Prologue 2'}, ...plain(1, 2)];
    const done = cid => Rules.pickUp(list, 'wc', {src: 'wc', cid, n: null, done: true, read: ['Prologue 1']}).c.id;
    assert.deepEqual([done('p1'), done('p2')], ['p2', 'c1']);
});

test('numbers that restart: every chapter has its own mark', () => {
    assert.equal(new Set(split.map(Rules.mark)).size, 6);
    assert.equal(Rules.label(split[3]), '1 (vol. 2)');
    const marks = new Set(['v1:1']);
    assert.deepEqual(split.filter(c => Rules.isRead(c, marks)).map(c => c.id), ['v1c1']);
});

test('numbers that restart: a bare old mark stays on the chapter it was made for', () => {
    assert.deepEqual(split.filter(c => Rules.isRead(c, new Set(['1', '2']))).map(c => c.id), ['v2c1', 'v2c2']);
});

test('numbers that restart: AniList progress counts through the volumes', () => {
    assert.deepEqual(split.filter(c => Rules.isRead(c, new Set(), 4)).map(c => c.id), ['v1c1', 'v1c2', 'v1c3', 'v2c1']);
    assert.equal(Rules.pickUp(split, 'md', {}, 3).c.id, 'v2c1');
});

test('numbers that restart: the last chapter of a volume leads to the next volume', () => {
    assert.equal(Rules.pickUp(split, 'md', {src: 'md', cid: 'v1c3', n: 3, done: true, read: ['v1:3']}).c.id, 'v2c1');
    assert.equal(Rules.following(split, 2, 'md', plain(4), 'wc').c.id, 'v2c1');
    assert.equal(Rules.following(split, 5, 'md', plain(4, 7), 'wc'), null);
});

test('a gap in one source is filled from the other', () => {
    assert.deepEqual(Rules.following(plain(1, 5), 0, 'md', plain(1, 2, 3), 'wc'), {src: 'wc', c: {id: 'c2', n: 2, vol: ''}, switched: true});
    assert.equal(Rules.following(plain(1, 2), 0, 'md', plain(1, 2), 'wc').src, 'md');
});

test('a chapter that was replaced by another upload is found again by its number', () => {
    const list = plain(1, 2, 3);
    assert.equal(Rules.position(list, 'c2', {}), 1);
    assert.equal(Rules.position(list, 'gone', {cid: 'gone', n: 2}), 1);
    assert.equal(Rules.position(list, 'gone', {cid: 'else', n: 2}), -1);
    assert.equal(Rules.position(split, 'gone', {cid: 'gone', n: 4}), 3);
    assert.equal(Rules.following(list, -1, 'md'), null);   // unknown: never "chapter 1 is next"
});

const cases = JSON.parse(readFileSync(new URL('./progress-vectors.json', import.meta.url), 'utf8'));
for (const c of cases.places) test('places: ' + c.name, () => {
    const got = Rules.mergePlaces(c.mine, {places: c.theirs, cleared: c.cleared || 0}, c.shift || 0, 'phone');
    const {gone = [], send, elsewhere, changed, ...titles} = c.expect;
    for (const k of gone) assert.equal(got.all[k], undefined);
    if (send) assert.deepEqual(got.send, send);
    if (elsewhere) assert.deepEqual(Object.keys(got.elsewhere), elsewhere);
    if (changed !== undefined) assert.equal(got.changed, changed);
    for (const [k, want] of Object.entries(titles)) for (const [f, v] of Object.entries(want)) assert.deepEqual(got.all[k][f], v, `${k}.${f}`);
    // Taking the same answer in again changes nothing more.
    const twice = Rules.mergePlaces(got.all, {places: c.theirs, cleared: c.cleared || 0}, c.shift || 0, 'phone');
    assert.deepEqual(twice.all, got.all);
});
for (const c of cases.picks) test('picks: ' + c.name, () => {
    const got = Rules.mergePicks(c.mine, c.theirs, c.shift || 0), {send, ...titles} = c.expect;
    assert.deepEqual(got.send, send);
    for (const [k, want] of Object.entries(titles)) for (const [f, v] of Object.entries(want)) assert.deepEqual(got.all[k][f], v);
});

test('what becomes of a report', () => {
    const v = Rules.verdict;
    assert.equal(v(200, true), 'done');
    assert.equal(v(200, false), 'later');   // a sign-in page also answers 200
    assert.equal(v(0, false), 'later');
    assert.equal(v(502, false), 'later');   // the tunnel's error page
    assert.equal(v(401, true), 'later');
    assert.equal(v(502, true), 'keep');     // AniList is down
    assert.equal(v(409, true), 'keep');     // AniList has to be connected again
    assert.equal(v(400, true), 'refused');
    assert.equal(v(404, true, 'Not found'), 'keep');   // a server from before this kind of report
    assert.equal(v(404, true, 'That title was not found.'), 'refused');
    assert.equal(v(403, true), 'keep');     // signed in differently for now
});
