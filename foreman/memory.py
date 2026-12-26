"""Work memory: hybrid search over your notes vault and past agent runs.

  BM25 (SQLite FTS5)  - exact terms: error strings, ticket keys, function names
                        (Postgres: full-text search, ranked by ts_rank and term rarity)
  vectors (optional)  - paraphrase; used only when an embedding provider is configured
  fusion              - Reciprocal Rank Fusion: score = sum(1 / (60 + rank))

Indexing is incremental: each chunk is keyed by content hash, so only changed text
is re-embedded. Sources: markdown notes (chunked by heading) and finished agent runs.
"""

from __future__ import annotations

import array
import hashlib
import heapq
import http.client
import json
import logging
import math
import operator
import os
import re
import sqlite3
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .config import env_number
from .db import PgConnection, add_column, has_index
from .errors import UserError
from .events import Tool
from .fetch import send
from .shaping import whole_number

SCHEMA_VERSION = 2  # v2: per-chunk document context (ctx) in embeddings and BM25
SCHEMA = """
CREATE TABLE IF NOT EXISTS mem_meta (k TEXT PRIMARY KEY, v TEXT);
CREATE TABLE IF NOT EXISTS mem_chunks (
  id INTEGER PRIMARY KEY, source TEXT, ref TEXT, title TEXT, ctx TEXT, text TEXT,
  hash TEXT UNIQUE, mtime REAL, vec BLOB, sig TEXT);
CREATE TABLE IF NOT EXISTS embed_cache (key TEXT PRIMARY KEY, dim INTEGER, vec BLOB, ts REAL);
CREATE VIRTUAL TABLE IF NOT EXISTS mem_fts USING fts5(
  title, ctx, text, content='mem_chunks', content_rowid='id', tokenize='porter unicode61');
CREATE TRIGGER IF NOT EXISTS mem_ai AFTER INSERT ON mem_chunks BEGIN
  INSERT INTO mem_fts(rowid, title, ctx, text) VALUES (new.id, new.title, new.ctx, new.text); END;
CREATE TRIGGER IF NOT EXISTS mem_ad AFTER DELETE ON mem_chunks BEGIN
  INSERT INTO mem_fts(mem_fts, rowid, title, ctx, text)
  VALUES ('delete', old.id, old.title, old.ctx, old.text); END;
"""
DROP_OLD = """
DROP TRIGGER IF EXISTS mem_ai;
DROP TRIGGER IF EXISTS mem_ad;
DROP TABLE IF EXISTS mem_fts;
DROP TABLE IF EXISTS mem_chunks;
"""
SET_VERSION = f"INSERT OR REPLACE INTO mem_meta VALUES ('schema', '{SCHEMA_VERSION}');\n"
# Postgres counterpart of mem_fts. Punctuation becomes spaces first, as FTS5 does it:
# otherwise "db_shim.py" is indexed as one host name and a search for "shim" misses it.
_PG_WORDS = "to_tsvector('english', regexp_replace(coalesce({}, ''), '[^[:alnum:]]+', ' ', 'g'))"
PG_FTS = f"""
ALTER TABLE mem_chunks ADD COLUMN IF NOT EXISTS fts tsvector GENERATED ALWAYS AS (
  setweight({_PG_WORDS.format("title")}, 'A') || setweight({_PG_WORDS.format("ctx")}, 'B') ||
  setweight({_PG_WORDS.format("text")}, 'C')) STORED;
CREATE INDEX IF NOT EXISTS mem_chunks_fts ON mem_chunks USING GIN (fts);
"""
PG_HAS_FTS = """SELECT 1 FROM pg_attribute
WHERE attrelid = 'mem_chunks'::regclass AND attname = 'fts' AND NOT attisdropped"""
PG_RANK = "ts_rank('{0, 0.5, 0.25, 1.0}', fts, phraseto_tsquery('english', ?), 1)"  # D, C, B, A
# `sig` holds one bit per dimension of `vec`, its sign. Comparing those is a hundred times
# faster than the real cosine and picks the candidates for it. Small indexes skip that step.
INDEXES = {
    "mem_chunks_sig": "CREATE INDEX IF NOT EXISTS mem_chunks_sig ON mem_chunks (sig);",
    "mem_chunks_ref": "CREATE INDEX IF NOT EXISTS mem_chunks_ref ON mem_chunks (source, ref);",
}
EXACT_LIMIT = 2000  # chunks up to which every vector is compared
CANDIDATES = 500
MAX_HITS = 50
ALL = "1=1"  # no restriction; SQLite then answers from the index alone
EMBED_TIMEOUT = 60.0  # seconds
PG_MAX_TERMS = 32  # one count per term, so cap what a pasted stack trace can cost
log = logging.getLogger(__name__)
# What a failing embedding API raises: network and HTTP errors, or a malformed reply.
EMBED_ERRORS = (OSError, http.client.HTTPException, KeyError, ValueError, TypeError)


def doc_context(ref: str, text: str) -> str:
    """What this note is about, prepended to every chunk: its path words + frontmatter
    summary (or first heading). A fact buried in a mixed 'Gotchas' section otherwise
    embeds without knowing which project it belongs to."""
    words = re.sub(r"[-_/.]+", " ", ref.removesuffix(".md"))
    m = re.search(r"\A---\n(.*?)\n---\n", text, re.S)
    summary = ""
    if m:
        s = re.search(r"^summary:\s*(.+?)(?=^\w+:|\Z)", m.group(1), re.S | re.M)
        summary = " ".join(s.group(1).split()) if s else ""
    if not summary:
        h = re.search(r"^# (.+)$", text, re.M)
        summary = h.group(1).strip() if h else ""
    return f"{words}: {summary}"[:400]


RRF_K = 60
# Below this cosine, a vector "match" is noise. Measured on a real 689-chunk vault with
# text-embedding-3-small: related queries top1 0.32-0.47; off-topic ("banana bread")
# top1 0.175. Tune with FOREMAN_MIN_SIM for other models.
MIN_SIM = env_number("FOREMAN_MIN_SIM", "0.25")
Embedder = Callable[[list[str]], list[list[float]]]


# --- embeddings ----------------------------------------------------------------------


def default_embedder() -> Embedder | None:
    """OpenAI-compatible /embeddings from $FOREMAN_EMBED_BASE_URL (a local server needs no
    key), OpenRouter or OpenAI; None if there is no key."""
    custom = os.environ.get("FOREMAN_EMBED_BASE_URL", "").strip().rstrip("/")
    for base, env in (
        *([(custom, "FOREMAN_EMBED_API_KEY")] if custom else []),
        ("https://openrouter.ai/api/v1", "OPENROUTER_API_KEY"),
        ("https://api.openai.com/v1", "OPENAI_API_KEY"),
    ):
        key = os.environ.get(env, "").strip()
        if key or base == custom:
            model = os.environ.get(
                "FOREMAN_EMBED_MODEL",
                "openai/text-embedding-3-small"
                if "openrouter" in base
                else "text-embedding-3-small",
            )

            def _embed(
                texts: list[str],
                base: str = base,
                key: str = key,
                model: str = model,
            ) -> list[list[float]]:
                return _embed_http(base, key, model, texts)

            _embed.model = model  # type: ignore[attr-defined]  # query-cache key
            return _embed
    return None


def _embed_http(base: str, key: str, model: str, texts: list[str]) -> list[list[float]]:
    reply = send(
        f"{base}/embeddings",
        method="POST",
        data=json.dumps({"model": model, "input": texts}).encode(),
        headers={
            **({"Authorization": f"Bearer {key}"} if key else {}),
            "Content-Type": "application/json",
        },
        timeout=EMBED_TIMEOUT,
    )
    rows = json.loads(reply)["data"]
    return [row["embedding"] for row in sorted(rows, key=lambda row: row["index"])]


def _pack(v: list[float]) -> bytes:
    norm = math.sqrt(sum(x * x for x in v)) or 1.0
    return array.array("f", (x / norm for x in v)).tobytes()  # store unit vectors


def _unpack(b: bytes) -> list[float]:
    a = array.array("f")
    a.frombytes(b)
    return a.tolist()


def _sign_bits(vec: Sequence[float]) -> int:
    return int("".join("1" if x > 0 else "0" for x in vec), 2)


def _signature(blob: bytes) -> str:
    """`<dimensions>:<sign bits as hex>`, so only vectors of one size are compared."""
    vec = array.array("f")
    vec.frombytes(blob)
    return f"{len(vec)}:{_sign_bits(vec):x}"


def _dot_fallback(a: Sequence[float], b: Sequence[float]) -> float:
    return sum(map(operator.mul, a, b))


# Runs once per stored chunk and query. math.sumprod (Python 3.12+) loops in C.
_dot: Callable[[Sequence[float], Sequence[float]], float] = getattr(math, "sumprod", _dot_fallback)


# --- chunking ------------------------------------------------------------------------


def chunk_markdown(text: str, max_chars: int = 1200) -> list[tuple[str, str]]:
    """Split on headings, then on paragraphs if a section is too long.
    Returns (heading, body) pairs; frontmatter is dropped."""
    text = re.sub(r"\A---\n.*?\n---\n", "", text, flags=re.S)
    parts: list[tuple[str, str]] = []
    head = ""
    buf: list[str] = []
    for line in text.splitlines():
        if re.match(r"#{1,4} ", line):
            if "".join(buf).strip():
                parts.append((head, "\n".join(buf).strip()))
            head, buf = line.lstrip("# ").strip(), []
        else:
            buf.append(line)
    if "".join(buf).strip():
        parts.append((head, "\n".join(buf).strip()))
    out = []
    for h, body in parts:
        while len(body) > max_chars:
            # prefer a paragraph break, then a bullet boundary, so a chunk holds whole facts
            cut = body.rfind("\n\n", 0, max_chars)
            if cut <= max_chars // 3:
                cut = body.rfind("\n- ", 0, max_chars)
            if cut <= max_chars // 3:
                cut = max_chars
            out.append((h, body[:cut].strip()))
            body = body[cut:].strip()
        if body:
            out.append((h, body))
    return out


# --- index + search ------------------------------------------------------------------


@dataclass
class Hit:
    ref: str
    title: str
    snippet: str
    source: str
    score: float
    via: str  # "bm25", "vector" or "both"
    text: str = ""  # full chunk, for agents


class Memory:
    def __init__(
        self,
        db: sqlite3.Connection,
        embed: Embedder | None = None,
        contextual: bool = True,
        max_chars: int = 500,
        per_doc: int = 2,
        operator: str = "",
    ) -> None:
        self.db, self.embed = db, embed
        self.contextual, self.max_chars, self.per_doc = contextual, max_chars, per_doc
        self.operator = operator  # the user who also sees runs without an owner
        self.embed_down = False  # set for the rest of an index pass once the API fails
        self._migrate()

    def _migrate(self) -> None:
        """Rebuild memory tables when the schema version changes (they are a cache of
        the vault: the next `index` refills them)."""
        self.db.executescript("CREATE TABLE IF NOT EXISTS mem_meta (k TEXT PRIMARY KEY, v TEXT);")
        # One query and one transaction: another connection may be creating the index right
        # now, and its tables without their version would look like an old index to drop.
        version, has_old = self.db.execute(
            "SELECT (SELECT v FROM mem_meta WHERE k='schema'), "
            "(SELECT 1 FROM sqlite_master WHERE name='mem_chunks')"
        ).fetchone()
        if version == str(SCHEMA_VERSION):
            self.db.executescript(SCHEMA)  # only reads when everything exists
        else:
            script = (DROP_OLD if has_old else "") + SCHEMA + SET_VERSION
            if not isinstance(self.db, PgConnection):  # there a script is one transaction
                script = f"BEGIN IMMEDIATE;\n{script}COMMIT;\n"
            try:
                self.db.executescript(script)
            except sqlite3.Error:
                self.db.rollback()
                raise
        add_column(self.db, "mem_chunks", "sig", "TEXT")
        for name, create in INDEXES.items():
            if not has_index(self.db, name):
                self.db.executescript(create)
        # Look first: even a no-op ALTER TABLE waits for every open transaction.
        if isinstance(self.db, PgConnection) and not self.db.execute(PG_HAS_FTS).fetchone():
            self.db.executescript(PG_FTS)
        self.db.commit()

    # --- indexing --------------------------------------------------------------------
    def _upsert(
        self, source: str, ref: str, chunks: list[tuple[str, str]], mtime: float, ctx: str = ""
    ) -> int:
        """Replace one document's chunks; unchanged chunks (same hash) keep their vectors.

        Embedding happens before the first write: it is a slow network call, and a write
        transaction held across it would lock out approvals and running agents. If it
        fails the chunks are stored without vectors (BM25 still finds them) and a later
        index fills the vectors in.
        """
        ctx = ctx if self.contextual else ""
        keep = {}
        for h, vec in self.db.execute(
            "SELECT hash, vec FROM mem_chunks WHERE source=? AND ref=?", (source, ref)
        ):
            keep[h] = vec
        new_rows: list[list[Any]] = []
        to_embed: list[int] = []
        for title, body in chunks:
            h = hashlib.sha256(f"{source}|{ref}|{ctx}|{title}|{body}".encode()).hexdigest()[:24]
            new_rows.append([source, ref, title, ctx, body, h, mtime, keep.get(h)])
            if keep.get(h) is None and self.embed and not self.embed_down:
                to_embed.append(len(new_rows) - 1)
        embedded = 0
        for i in range(0, len(to_embed), 64):
            assert self.embed is not None
            batch = to_embed[i : i + 64]
            texts = [f"{new_rows[j][3]}\n{new_rows[j][2]}\n{new_rows[j][4]}"[:6000] for j in batch]
            try:
                packed = [_pack(v) for v in self.embed(texts)]
                for j, blob in zip(batch, packed, strict=True):
                    new_rows[j][7] = blob
            except EMBED_ERRORS as exc:
                log.warning("embedding failed, indexing without vectors: %s", exc)
                self.embed_down = True  # do not wait for a timeout on every other note
                break
            embedded += len(batch)
        self.db.execute("DELETE FROM mem_chunks WHERE source=? AND ref=?", (source, ref))
        self.db.executemany(
            "INSERT OR IGNORE INTO mem_chunks (source,ref,title,ctx,text,hash,mtime,vec,sig) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            [(*row, _signature(row[7]) if row[7] else None) for row in new_rows],
        )
        self.db.commit()  # per document, so no write lock is held during the next embedding
        return embedded

    def _missing_vectors(self, source: str) -> set[str]:
        """Documents indexed without vectors: no key back then, or the API was down."""
        if not self.embed:
            return set()
        return {
            r
            for (r,) in self.db.execute(
                "SELECT DISTINCT ref FROM mem_chunks WHERE source=? AND vec IS NULL", (source,)
            )
        }

    def index_vault(self, root: Path) -> dict:
        root = Path(root)
        if not root.is_dir():
            # An unplugged drive looks like a vault whose notes were all deleted.
            raise UserError(f"notes folder {root} not found; the index was left as it is")
        seen, changed, embedded = set(), 0, 0
        known = dict(
            self.db.execute("SELECT ref, MAX(mtime) FROM mem_chunks WHERE source='kb' GROUP BY ref")
        )
        self.embed_down = False
        missing = self._missing_vectors("kb")
        for f in root.rglob("*.md"):
            if ".obsidian" in f.parts or ".git" in f.parts or not f.is_file():
                continue
            ref = f.relative_to(root).as_posix()
            seen.add(ref)
            mtime = f.stat().st_mtime
            if known.get(ref) == mtime and (ref not in missing or self.embed_down):
                continue
            text = f.read_text(encoding="utf-8", errors="ignore")
            chunks = [(h or f.stem, b) for h, b in chunk_markdown(text, self.max_chars)]
            embedded += self._upsert("kb", ref, chunks, mtime, doc_context(ref, text))
            changed += 1
        if known and not seen:  # an unmounted volume is an empty folder
            raise UserError(f"no notes in {root}; the index was left as it is")
        removed = [r for r in known if r not in seen]
        for r in removed:
            self.db.execute("DELETE FROM mem_chunks WHERE source='kb' AND ref=?", (r,))
        self.db.commit()
        return {
            "files": len(seen),
            "changed": changed,
            "removed": len(removed),
            "embedded": embedded,
        }

    def index_runs(self) -> int:
        """Finished agent answers become memory too ("what did Foreman tell me about X?")."""
        n = 0
        # Raw output of a wrapped server is not an answer and may hold secrets. Earlier
        # versions indexed it.
        self.db.execute(
            "DELETE FROM mem_chunks WHERE source='run' AND title LIKE ?", ("mcp_proxy_tool:%",)
        )
        self.db.commit()
        if not self.db.execute("SELECT 1 FROM sqlite_master WHERE name='runs2'").fetchone():
            return 0
        indexed = {
            r for (r,) in self.db.execute("SELECT DISTINCT ref FROM mem_chunks WHERE source='run'")
        }
        self.embed_down = False
        missing = self._missing_vectors("run")
        # Ids first, then one answer at a time: all of them together can be large.
        finished = self.db.execute(
            "SELECT id FROM runs2 WHERE status='done' AND output IS NOT NULL "
            "AND agent NOT IN ('mcp_tool','mcp_proxy_tool')"
        ).fetchall()
        for (rid,) in finished:
            ref = f"run:{rid}"
            if ref in indexed and (ref not in missing or self.embed_down):
                continue
            row = self.db.execute(
                "SELECT agent, input, output, updated FROM runs2 WHERE id=? AND output IS NOT NULL",
                (rid,),
            ).fetchone()
            if row is None:  # pruned or reopened meanwhile
                continue
            agent, asked, answer, updated = row
            self._upsert("run", ref, [(f"{agent}: {asked[:120]}", answer[:4000])], updated)
            n += 1
        self.db.commit()
        return n

    # --- search ----------------------------------------------------------------------
    def _visible(self, owner: str | None) -> tuple[str, tuple]:
        """SQL condition for the chunks this run owner may see (None = local, everything).
        Notes are shared; an answer belongs to whoever owns its run."""
        if owner is None:
            return ALL, ()
        if not self.db.execute("SELECT 1 FROM sqlite_master WHERE name='run_owners'").fetchone():
            return "source<>'run'", ()
        whose, more = "owner=?", ""
        if owner == self.operator:
            # Also what nobody owns. An answer without run and owner is not that: older
            # versions of `foreman prune` deleted both, whoever it belonged to.
            whose = "owner IN (?, '')"
            more = (
                " OR ref IN (SELECT 'run:' || id FROM runs2 "
                "WHERE id NOT IN (SELECT run_id FROM run_owners))"
            )
        mine = f"SELECT 'run:' || run_id FROM run_owners WHERE {whose}"
        return f"(source<>'run' OR ref IN ({mine}){more})", (owner,)

    def _bm25(self, query: str, k: int, owner: str | None = None) -> list[int]:
        terms = re.findall(r"\w+", query)
        if not terms:
            return []
        if isinstance(self.db, PgConnection):
            return self._pg_keywords(terms, k, owner)
        q = " OR ".join(f'"{t}"' for t in terms)
        visible, who = self._visible(owner)
        try:
            return [
                r[0]
                for r in self.db.execute(
                    "SELECT rowid FROM mem_fts WHERE mem_fts MATCH ? "
                    f"AND rowid IN (SELECT id FROM mem_chunks WHERE {visible}) "
                    "ORDER BY bm25(mem_fts, 2.0, 0.5, 1.0) LIMIT ?",
                    (q, *who, k),
                )
            ]
        except sqlite3.OperationalError:
            return []  # this SQLite was built without FTS5

    def _pg_keywords(self, terms: list[str], k: int, owner: str | None = None) -> list[int]:
        """Any-term match, like the FTS5 query. ts_rank ignores how rare a word is, so each
        term is weighted by its inverse document frequency, as BM25 does."""
        total = self.db.execute("SELECT COUNT(*) FROM mem_chunks").fetchone()[0]
        weights: list[float] = []
        found: list[str] = []
        for term in list(dict.fromkeys(t.lower().replace("_", " ") for t in terms))[:PG_MAX_TERMS]:
            n = self.db.execute(
                "SELECT COUNT(*) FROM mem_chunks WHERE fts @@ phraseto_tsquery('english', ?)",
                (term,),
            ).fetchone()[0]
            if n:  # stop words and unknown words match nothing
                found.append(term)
                weights.append(math.log(1 + (total - n + 0.5) / (n + 0.5)))
        if not found:
            return []
        score = " + ".join([f"? * {PG_RANK}"] * len(found))
        match = " || ".join(["phraseto_tsquery('english', ?)"] * len(found))
        params = [p for pair in zip(weights, found, strict=True) for p in pair]
        visible, who = self._visible(owner)
        rows = self.db.execute(
            f"SELECT id FROM mem_chunks WHERE fts @@ ({match}) AND {visible} "
            f"ORDER BY {score} DESC, id LIMIT ?",
            (*found, *who, *params, k),
        )
        return [r[0] for r in rows]

    def _embed_query(self, query: str) -> list[float]:
        """Query embedding, cached on disk by (embedder fingerprint, query).

        Repeated searches are the common case for agents (same question re-asked
        across runs), and each uncached call is a paid API round-trip. The cache
        key includes whatever identity the embedder exposes (`model` attr or
        function name); dimension mismatches against chunk vectors are filtered
        in _vector, so a model switch degrades to BM25 instead of wrong scores.
        """
        fp = str(getattr(self.embed, "model", "") or getattr(self.embed, "__name__", ""))
        key = hashlib.sha256(f"{fp}|{query}".encode()).hexdigest()
        row = self.db.execute("SELECT vec FROM embed_cache WHERE key=?", (key,)).fetchone()
        if row:
            return _unpack(row[0])
        embed = self.embed
        assert embed is not None
        vec = embed([query])[0]
        packed = _pack(vec)
        self.db.execute(
            "INSERT OR REPLACE INTO embed_cache VALUES (?,?,?,?)",
            (key, len(vec), packed, time.time()),
        )
        self.db.commit()
        return _unpack(packed)  # unit length, exactly what a cache hit returns

    def _candidates(self, q: list[float], visible: str, who: tuple) -> list[int] | None:
        """The chunks most likely to be near `q`; None when comparing all of them is fine."""
        if self.db.execute("SELECT COUNT(*) FROM mem_chunks").fetchone()[0] <= EXACT_LIMIT:
            return None
        self._add_signatures()
        want = _sign_bits(q)
        rows = self.db.execute(
            "SELECT id, sig FROM mem_chunks WHERE sig LIKE ?"
            + ("" if visible == ALL else f" AND {visible}"),
            (f"{len(q)}:%", *who),
        )
        near = heapq.nsmallest(
            CANDIDATES,
            ((want ^ int(sig.partition(":")[2], 16)).bit_count() << 40 | cid for cid, sig in rows),
        )
        return [both & (1 << 40) - 1 for both in near]

    def _add_signatures(self) -> None:
        """For vectors that an older version stored."""
        while old := self.db.execute(
            "SELECT id, vec FROM mem_chunks WHERE sig IS NULL AND vec IS NOT NULL LIMIT 1000"
        ).fetchall():
            self.db.executemany(
                "UPDATE mem_chunks SET sig=? WHERE id=?", [(_signature(v), i) for i, v in old]
            )
            self.db.commit()

    def _vector(self, query: str, k: int, owner: str | None = None) -> list[int]:
        if not self.embed:
            return []
        try:
            q = self._embed_query(query)
        except EMBED_ERRORS as exc:
            log.warning("query embedding failed, using BM25 only: %s", exc)
            return []
        scored = []
        visible, who = self._visible(owner)
        try:
            near = self._candidates(q, visible, who)
        except sqlite3.OperationalError as exc:  # no signatures yet and the database is busy
            log.warning("comparing every vector: %s", exc)
            self.db.rollback()
            near = None
        if near is not None:
            visible, who = f"id IN ({','.join('?' * len(near)) or 'NULL'})", tuple(near)
        for cid, blob in self.db.execute(
            f"SELECT id, vec FROM mem_chunks WHERE vec IS NOT NULL AND {visible}", who
        ):
            v = array.array("f")
            v.frombytes(blob)
            if len(v) != len(q):
                continue  # stale-dimension vector
            sim = _dot(q, v)  # cosine (unit vectors)
            if sim >= MIN_SIM:
                scored.append((sim, cid))
        scored.sort(reverse=True)
        return [cid for _, cid in scored[:k]]

    def search(
        self, query: str, k: int = 6, per_doc: int | None = None, owner: str | None = None
    ) -> list[Hit]:
        """Hybrid search. `per_doc` caps chunks per note, so one long note cannot fill
        every slot (diversification); defaults to self.per_doc. `owner` hides other users'
        answers."""
        k = whole_number(k, "k", 1, MAX_HITS)
        per_doc = self.per_doc if per_doc is None else per_doc
        bm, vec = self._bm25(query, 50, owner), self._vector(query, 50, owner)
        fused: dict[int, float] = {}
        for ranking in (bm, vec):
            for rank, cid in enumerate(ranking):
                fused[cid] = fused.get(cid, 0.0) + 1.0 / (RRF_K + rank + 1)
        ranked = sorted(fused.items(), key=lambda x: -x[1])
        if per_doc:
            refs = (
                dict(
                    self.db.execute(
                        f"SELECT id, ref FROM mem_chunks "
                        f"WHERE id IN ({','.join('?' * len(ranked))})",
                        [c for c, _ in ranked],
                    )
                )
                if ranked
                else {}
            )
            counts: dict[str, int] = {}
            top = []
            for cid, score in ranked:
                r = refs.get(cid)
                if r is None:
                    continue
                if counts.get(r, 0) < per_doc:
                    counts[r] = counts.get(r, 0) + 1
                    top.append((cid, score))
                if len(top) == k:
                    break
        else:
            top = ranked[:k]
        hits = []
        for cid, score in top:
            row = self.db.execute(
                "SELECT source, ref, title, text FROM mem_chunks WHERE id=?", (cid,)
            ).fetchone()
            if row is None:  # the note was indexed again meanwhile
                continue
            src, ref, title, text = row
            via = "both" if cid in bm and cid in vec else ("bm25" if cid in bm else "vector")
            hits.append(Hit(ref, title, _snippet(text, query), src, round(score, 5), via, text))
        return hits

    def stats(self) -> dict:
        """Asked for every MCP request, so it counts from indexes and does not read the
        vectors: a row with a signature has one."""
        n, v = self.db.execute("SELECT COUNT(*), COUNT(sig) FROM mem_chunks").fetchone()
        v += self.db.execute("SELECT COUNT(vec) FROM mem_chunks WHERE sig IS NULL").fetchone()[0]
        docs = self.db.execute("SELECT COUNT(DISTINCT ref) FROM mem_chunks").fetchone()[0]
        cached = self.db.execute("SELECT COUNT(*) FROM embed_cache").fetchone()[0]
        return {"chunks": n, "with_vectors": v, "documents": docs, "cached_query_vectors": cached}

    def tool(self) -> Tool:
        def run(query: str, k: int = 6, owner: str | None = None) -> str:
            hits = self.search(query, k, owner=owner)
            # Agents get a passage, not a display snippet: a 220-char cut once hid the
            # actual fix from the model even though retrieval had ranked the right chunk.
            return (
                "\n\n".join(
                    f"[{h.ref} > {h.title}] ({h.via})\n{_snippet(h.text, query, 900)}" for h in hits
                )
                or "(no matches in memory)"
            )

        return Tool(
            "memory_search",
            "Hybrid search over the user's notes and past Foreman answers. Use for "
            "'how did I fix X', past decisions, setup steps. Cite the [ref] you use.",
            {
                "type": "object",
                "properties": {"query": {"type": "string"}, "k": {"type": "integer"}},
                "required": ["query"],
            },
            lambda query, k=6: run(query, k),
            for_owner=lambda owner: lambda query, k=6: run(query, k, owner),
        )


def _snippet(text: str, query: str, width: int = 220) -> str:
    """The `width`-char window holding the most distinct query terms (not just the first hit)."""
    terms = {t.lower() for t in re.findall(r"\w+", query) if len(t) > 2}
    low = text.lower()
    if len(text) <= width:
        return text.replace("\n", " ").strip()
    positions = sorted((m.start(), t) for t in terms for m in re.finditer(re.escape(t), low))
    best, best_start = -1, 0
    for i, (pos, _) in enumerate(positions):
        start = max(0, pos - width // 4)
        found = {t for p, t in positions[i:] if p < start + width}
        if len(found) > best:
            best, best_start = len(found), start
    s = text[best_start : best_start + width].replace("\n", " ").strip()
    return ("..." if best_start else "") + s + ("..." if best_start + width < len(text) else "")
