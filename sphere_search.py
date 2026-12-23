"""Search by meaning over a site's catalogue, in PostgreSQL with pgvector (manga and anime; the same file in both:
change one, copy it to the other).

A title is found by two scores in one exact scan (about ten thousand rows: no index needed):
  * dense: the mean of static word vectors (minishlab/potion-base-8M, MIT licence, stored as 8-bit numbers in
    search_model.bin). No model server and no extra package: a query costs well under a millisecond;
  * sparse: BM25 over word stems, kept as pgvector sparsevec (one hashed dimension per stem).

Measured on 39 "what was it called" queries against 8,943 titles (2026-12-23): BM25 alone put the right title in the
first ten 31 times, this model alone 28, the two together 33-35; a 300 MB model that needs a server, blended the same
way, 32-34.

Tables (made here, not in the site's migrations: they need the extension `vector`, which only the cluster's Database
resource can create, and a site must start without it):
  catalog         id (AniList id), titles, tags, body, position (popularity order), extra (what a card shows), hash
  search_vectors  (id, model): the vectors, with the model's name and dimension. Another model = another set of rows
                  beside the old ones, then the old ones go: a rebuild, never a migration
  search_terms    (model, term): in how many titles a stem occurs (the rarity half of BM25)
"""
from __future__ import annotations

import hashlib
import json
import math
import mmap
import re
import struct
import threading
import time
import unicodedata
import zlib
from collections import Counter
from html import unescape
from itertools import zip_longest
from pathlib import Path

try:
    from psycopg.types.json import Jsonb
except ImportError:   # pragma: no cover - no database then either
    Jsonb = None

MODEL = "potion-base-8M-int8+bm25"   # change the name whenever the vectors change
MODEL_FILE = Path(__file__).resolve().parent / "search_model.bin"
MEANING_WEIGHT = 1.5   # best of 1-2 in the measurement; the results barely move in that range
FLOOR = 0.5   # a title that scores under this share of the best one is noise (a name typed: nothing else has the word)
TERMS = 1_000_000_000   # sparsevec's most dimensions
TYPICAL_WORDS = 80      # BM25's average length, fixed so that a new title never changes the other rows
STOP = frozenset("a an the of and or to in is are be his her he she who whose with for from on by it its at as that this "
                 "only one wants has have into can they them their not no".split())

SCHEMA = """
create table if not exists catalog (id bigint primary key, titles text[] not null, tags text[] not null default '{}',
  body text not null default '', position integer not null default 0, extra jsonb not null default '{}',
  hash text not null, updated_at timestamptz not null default now());
create table if not exists search_vectors (id bigint not null references catalog on delete cascade, model text not null,
  dims integer not null, dense vector not null, sparse sparsevec not null, hash text not null,
  updated_at timestamptz not null default now(), primary key (id, model), check (vector_dims(dense) = dims));
create table if not exists search_terms (model text not null, term integer not null, titles integer not null,
  primary key (model, term));
"""


# ---- words and vectors ----
def _stem(word):
    for end in ("ing", "ed", "es", "s"):
        if word.endswith(end) and len(word) - len(end) >= 3:
            return word[:-len(end)]
    return word


def stems(text):
    return [_stem(w) for w in re.findall(r"[a-z0-9]+", text.lower()) if w not in STOP]


def _term(stem):
    return zlib.crc32(stem.encode()) % TERMS + 1


def _punctuation(c):
    n = ord(c)
    return 33 <= n <= 47 or 58 <= n <= 64 or 91 <= n <= 96 or 123 <= n <= 126 or unicodedata.category(c)[0] == "P"


def _cjk(n):
    return (0x4E00 <= n <= 0x9FFF or 0x3400 <= n <= 0x4DBF or 0x20000 <= n <= 0x2CEAF or 0xF900 <= n <= 0xFAFF
            or 0x2F800 <= n <= 0x2FA1F)


def _words(text):
    """BERT's uncased pre-tokenizer: control characters out, accents off, lower case, CJK and punctuation alone."""
    out = []
    for c in text:
        if c in "\t\n\r" or unicodedata.category(c) == "Zs":
            out.append(" ")
        elif c not in "\0\ufffd" and unicodedata.category(c)[0] != "C":
            out.append(f" {c} " if _cjk(ord(c)) else c)
    text = "".join(c for c in unicodedata.normalize("NFD", "".join(out)) if unicodedata.category(c) != "Mn").lower()
    return "".join(f" {c} " if _punctuation(c) else c for c in text).split()


class Model:
    """search_model.bin: magic, rows, dims, vocabulary size; the vocabulary (UTF-8, one token a line); a scale per row
    (float32); then rows x dims signed bytes, read from the file as needed (the pods share the page cache)."""

    def __init__(self, path=MODEL_FILE):
        with open(path, "rb") as f:
            self.map = mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ)
        magic, self.rows, self.dims, size = struct.unpack_from("<4sIII", self.map)
        if magic != b"SSM1" or len(self.map) != 16 + size + self.rows * (4 + self.dims):
            raise ValueError("search_model.bin is not a search model")
        self.vocab = {w: n for n, w in enumerate(self.map[16:16 + size].decode("utf-8").split("\n"))}
        self.scales, self.table = 16 + size, 16 + size + 4 * self.rows

    def tokens(self, text):
        out, vocab = [], self.vocab
        for word in _words(text):
            if word in vocab:
                out.append(vocab[word])
                continue
            if len(word) > 100:
                continue
            at, pieces = 0, []
            while at < len(word):
                for end in range(len(word), at, -1):
                    n = vocab.get(("##" if at else "") + word[at:end])
                    if n is not None:
                        break
                else:   # a word with an unknown part has no vector
                    pieces = []
                    break
                pieces.append(n)
                at = end
            out += pieces
        return out

    def dense(self, text):
        """The text's unit vector, or None when no word of it is known."""
        total = [0.0] * self.dims
        for n, times in Counter(self.tokens(text)).items():
            scale = struct.unpack_from("<f", self.map, self.scales + 4 * n)[0] * times
            row = struct.unpack_from(f"<{self.dims}b", self.map, self.table + n * self.dims)
            total = [t + scale * v for t, v in zip(total, row)]
        size = sum(t * t for t in total) ** 0.5
        return [t / size for t in total] if size else None


_model, _model_lock = None, threading.Lock()


def model():
    global _model
    with _model_lock:
        if _model is None:
            _model = Model()
        return _model


def _vec(values):
    return "[" + ",".join(f"{v:.5g}" for v in values) + "]"


def _sparse(weights):
    return "{" + ",".join(f"{n}:{w:.5g}" for n, w in sorted(weights.items())) + f"}}/{TERMS}"


def document(titles, tags, body):
    """The text that stands for a title: its first names, its tags and the start of its description."""
    return f"{' / '.join(titles[:3])}. {', '.join(tags)}. {body}"[:1500]


def vectors(text):
    """(dense, sparse, terms) of a catalogue text, the first two as pgvector literals; None when it says nothing."""
    dense, counts = model().dense(text), Counter(map(_term, stems(text)))
    if dense is None or not counts:
        return None
    longer = 0.3 + 0.9 * sum(counts.values()) / TYPICAL_WORDS   # BM25 with k1 1.2, b 0.75
    return _vec(dense), _sparse({t: n * 2.2 / (n + longer) for t, n in counts.items()}), list(counts)


# ---- results ----
def titled(q, m):
    """True when the words typed are in one of the title's names."""
    names = [n.casefold() for n in [m.get("title"), m.get("romaji"), m.get("english"), m.get("native"), *(m.get("synonyms") or [])] if n]
    plain = lambda text: re.sub(r"[^a-z0-9]+", "", text.casefold())  # noqa: E731
    words, whole = q.casefold().split(), plain(q)
    return any(all(w in n for w in words) or (len(whole) > 2 and whole in plain(n)) for n in names)


def blend(q, by_title, by_meaning):
    """The site's title results and the ones found by meaning, as one list: names that hold the words typed come first.
    With none, a few words are taken as a misspelt title (the two lists alternate, titles first) and a longer text as a
    description (alternating, meaning first)."""
    exact = [m for m in by_title if titled(q, m)]
    loose = [m for m in by_title if not titled(q, m)]
    if exact:
        order = exact + loose + by_meaning[:12]
    else:
        first, second = (loose, by_meaning) if len(q.split()) < 4 else (by_meaning, loose)
        order = [m for pair in zip_longest(first, second) for m in pair if m]
    once = {}
    for m in order:
        once.setdefault(m["id"], m)   # found both ways: its first place counts
    return list(once.values())[:40]


def mangadex_text(a):
    """{titles, tags, body} of a MangaDex manga record's attributes."""
    names = list((a.get("title") or {}).values()) + [
        v for t in a.get("altTitles") or [] for k, v in t.items() if k in ("en", "ja-ro", "ko-ro", "zh-ro")]
    about = a.get("description")
    about = (about.get("en") if isinstance(about, dict) else "") or ""
    about = re.split(r"\n---|\n\*\*|\n_{3}|\[Official", about)[0]   # the links and notes below the synopsis
    about = re.sub(r"<[^>]+>", "", re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", about))
    return {"titles": list(dict.fromkeys(names))[:12], "body": unescape(about).strip(),
            "tags": [n for t in a.get("tags") or [] if (n := ((t.get("attributes") or {}).get("name") or {}).get("en"))]}


# ---- the catalogue ----
def row_hash(titles, tags, body):
    return hashlib.sha256(json.dumps([titles, tags, body], ensure_ascii=False).encode()).hexdigest()[:24]


class Search:
    """`db`: the site's sphere_pg.Db. Every read answers with nothing when search is off (no database, no extension, no
    vectors yet) or fails: the site's own search never depends on it."""

    def __init__(self, db, log=print):
        self.db, self.log = db, log
        self.checked, self.ready = 0.0, False

    def setup(self, c):
        """Makes the tables; False without the extension. For the indexer."""
        if c.execute("select to_regtype('vector') is null").fetchone()[0]:
            return False
        c.execute(SCHEMA)
        return True

    def on(self):
        """True when there are vectors of this model; asked at most once a minute."""
        if not self.db.enabled or not self.db.ready.is_set():
            return False
        if time.monotonic() - self.checked > 60 or not self.checked:
            self.checked = time.monotonic()
            with self.db.conn() as c:
                # exists() on a missing table would be an error at parse time, so in two steps
                self.ready = bool(c.execute("select to_regclass('search_vectors') is not null").fetchone()[0]) and \
                    c.execute("select exists (select 1 from search_vectors where model = %s)", (MODEL,)).fetchone()[0]
        return self.ready

    def _quietly(self, make):
        try:
            return make() if self.on() else []
        except Exception as e:   # noqa: BLE001 - an extra, never the reason a page fails
            self.log(f"[search] {type(e).__name__}: {str(e)[:160]}")
            return []

    def by_text(self, query, limit=20):
        """[(id, score)] of the titles that fit the words or their meaning, best first."""
        return self._quietly(lambda: self._by_text(query, limit))

    def _by_text(self, query, limit):
        dense, terms = model().dense(query), sorted(set(map(_term, stems(query))))
        if dense is None:
            return []
        with self.db.conn() as c:
            total = c.execute("select count(*) from search_vectors where model = %s", (MODEL,)).fetchone()[0]
            found = dict(c.execute("select term, titles from search_terms where model = %s and term = any(%s)",
                                   (MODEL, terms)).fetchall())
            rare = {t: math.log(1 + (total - n + 0.5) / (n + 0.5)) for t, n in found.items() if n}
            words = "-(sparse <#> %(sparse)s::sparsevec)" if rare else "0::float8"
            rows = c.execute(
                f"with s as materialized (select id, {words} as word, 1 - (dense <=> %(dense)s::vector) as near "
                "from search_vectors where model = %(model)s), m as (select greatest(max(word), 1e-9) as top from s) "
                "select id, word / top + %(weight)s * near as score from s, m order by score desc, id limit %(limit)s",
                {"sparse": _sparse(rare), "dense": _vec(dense), "model": MODEL, "weight": MEANING_WEIGHT,
                 "limit": limit}).fetchall()
        return [(r[0], float(r[1])) for r in rows if r[1] >= FLOOR * rows[0][1]]

    def like(self, item_id, limit=20):
        """The ids of the titles nearest in meaning to this one, best first."""
        return self._quietly(lambda: self._like(item_id, limit))

    def _like(self, item_id, limit):
        with self.db.conn() as c:
            return [r[0] for r in c.execute(
                "select v.id from search_vectors v, (select dense from search_vectors where id = %(id)s and model = %(model)s) q "
                "where v.model = %(model)s and v.id <> %(id)s order by v.dense <=> q.dense, v.id limit %(limit)s",
                {"id": item_id, "model": MODEL, "limit": limit}).fetchall()]

    def cards(self, ids):
        """{id: extra} of these titles, for a site that shows them from the catalogue."""
        def make():
            with self.db.conn() as c:
                return c.execute("select id, extra from catalog where id = any(%s)", (list(ids),)).fetchall()
        return dict(self._quietly(make)) if ids else {}

    # ---- the indexer (a job of its own, one connection) ----
    def store(self, c, items):
        """Upserts catalogue rows ({id, titles, tags, body, position, extra}); every one is stamped updated_at,
        so a run can tell what it has seen; the vectors go by the hash."""
        for i in items:
            clean = {k: [str(x).replace("\0", "") for x in i.get(k) or []] for k in ("titles", "tags")}
            body = str(i.get("body") or "").replace("\0", "")[:4000]
            c.execute(
                "insert into catalog (id, titles, tags, body, position, extra, hash) values (%s, %s, %s, %s, %s, %s, %s) "
                "on conflict (id) do update set titles = excluded.titles, tags = excluded.tags, body = excluded.body, "
                "position = excluded.position, extra = excluded.extra, hash = excluded.hash, updated_at = now()",
                (i["id"], clean["titles"], clean["tags"], body, i.get("position") or 0, Jsonb(i.get("extra") or {}),
                 row_hash(clean["titles"], clean["tags"], body)))

    def build(self, c, batch=100, rest=0.2):
        """Makes the missing and outdated vectors, `batch` titles a transaction (`c` is autocommit). Stopped halfway,
        the next run goes on where it was. Then the word counts, and other models' rows go."""
        done = 0
        while True:
            rows = c.execute(
                "select c.id, c.titles, c.tags, c.body, c.hash from catalog c left join search_vectors v on v.id = c.id and "
                "v.model = %s where v.hash is distinct from c.hash order by c.id limit %s", (MODEL, batch)).fetchall()
            if not rows:
                break
            with c.transaction():
                for item_id, titles, tags, body, row in rows:
                    got = vectors(document(titles, tags, body))
                    if got is None:   # nothing to say about it: out, or it would be asked about forever
                        c.execute("delete from catalog where id = %s", (item_id,))
                        continue
                    c.execute("insert into search_vectors (id, model, dims, dense, sparse, hash) values (%s, %s, %s, %s, %s, %s) "
                              "on conflict (id, model) do update set dims = excluded.dims, dense = excluded.dense, "
                              "sparse = excluded.sparse, hash = excluded.hash, updated_at = now()",
                              (item_id, MODEL, model().dims, got[0], got[1], row))
            done += len(rows)
            time.sleep(rest)
        counts = Counter()
        for titles, tags, body in c.execute("select titles, tags, body from catalog"):
            counts.update(set(map(_term, stems(document(titles, tags, body)))))
        with c.transaction():
            c.execute("delete from search_terms")
            with c.cursor().copy("copy search_terms (model, term, titles) from stdin") as copy:
                for term, n in counts.items():
                    copy.write_row((MODEL, term, n))
            c.execute("delete from search_vectors where model <> %s", (MODEL,))
        return done
