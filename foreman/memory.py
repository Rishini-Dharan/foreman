"""Work memory: hybrid search over your notes vault and past agent runs.

  BM25 (SQLite FTS5)  - exact terms: error strings, ticket keys, function names
  vectors (optional)  - paraphrase; used only when an embedding provider is configured
  fusion              - Reciprocal Rank Fusion: score = sum(1 / (60 + rank))

Indexing is incremental: each chunk is keyed by content hash, so only changed text
is re-embedded. Sources: markdown notes (chunked by heading) and finished agent runs.
"""

from __future__ import annotations

import array
import hashlib
import json
import math
import os
import re
import sqlite3
import time
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from .events import Tool

SCHEMA = """
CREATE TABLE IF NOT EXISTS mem_chunks (
  id INTEGER PRIMARY KEY, source TEXT, ref TEXT, title TEXT, text TEXT,
  hash TEXT UNIQUE, mtime REAL, vec BLOB);
CREATE VIRTUAL TABLE IF NOT EXISTS mem_fts USING fts5(
  title, text, content='mem_chunks', content_rowid='id', tokenize='porter unicode61');
CREATE TRIGGER IF NOT EXISTS mem_ai AFTER INSERT ON mem_chunks BEGIN
  INSERT INTO mem_fts(rowid, title, text) VALUES (new.id, new.title, new.text); END;
CREATE TRIGGER IF NOT EXISTS mem_ad AFTER DELETE ON mem_chunks BEGIN
  INSERT INTO mem_fts(mem_fts, rowid, title, text) VALUES ('delete', old.id, old.title, old.text); END;
"""

RRF_K = 60
# Below this cosine, a vector "match" is noise. Measured on a real 689-chunk vault with
# text-embedding-3-small: related queries top1 0.32-0.47; off-topic ("banana bread")
# top1 0.175. Tune with FOREMAN_MIN_SIM for other models.
MIN_SIM = float(os.environ.get("FOREMAN_MIN_SIM", "0.25"))
Embedder = Callable[[list[str]], list[list[float]]]


# --- embeddings ----------------------------------------------------------------------

def default_embedder() -> Embedder | None:
    """OpenAI-compatible /embeddings via OpenRouter or OpenAI; None if no key."""
    for base, env in (("https://openrouter.ai/api/v1", "OPENROUTER_API_KEY"),
                      ("https://api.openai.com/v1", "OPENAI_API_KEY")):
        key = os.environ.get(env, "").strip()
        if key:
            model = os.environ.get("FOREMAN_EMBED_MODEL",
                                   "openai/text-embedding-3-small" if "openrouter" in base
                                   else "text-embedding-3-small")
            return lambda texts, base=base, key=key, model=model: _embed_http(base, key, model, texts)
    return None


def _embed_http(base: str, key: str, model: str, texts: list[str]) -> list[list[float]]:
    req = urllib.request.Request(
        f"{base}/embeddings", method="POST",
        data=json.dumps({"model": model, "input": texts}).encode(),
        headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=60) as r:
        data = json.loads(r.read())["data"]
    return [d["embedding"] for d in sorted(data, key=lambda d: d["index"])]


def _pack(v: list[float]) -> bytes:
    norm = math.sqrt(sum(x * x for x in v)) or 1.0
    return array.array("f", (x / norm for x in v)).tobytes()   # store unit vectors


def _unpack(b: bytes) -> array.array:
    a = array.array("f")
    a.frombytes(b)
    return a


# --- chunking ------------------------------------------------------------------------

def chunk_markdown(text: str, max_chars: int = 1200) -> list[tuple[str, str]]:
    """Split on headings, then on paragraphs if a section is too long.
    Returns (heading, body) pairs; frontmatter is dropped."""
    text = re.sub(r"\A---\n.*?\n---\n", "", text, flags=re.S)
    parts, head, buf = [], "", []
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
            cut = body.rfind("\n\n", 0, max_chars)
            cut = cut if cut > max_chars // 3 else max_chars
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
    via: str          # "bm25", "vector" or "both"
    text: str = ""    # full chunk, for agents


class Memory:
    def __init__(self, db: sqlite3.Connection, embed: Embedder | None = None):
        self.db, self.embed = db, embed
        self.db.executescript(SCHEMA)

    # --- indexing --------------------------------------------------------------------
    def _upsert(self, source: str, ref: str, chunks: list[tuple[str, str]], mtime: float) -> int:
        """Replace one document's chunks; unchanged chunks (same hash) keep their vectors."""
        keep = {}
        for cid, h, vec in self.db.execute("SELECT id, hash, vec FROM mem_chunks WHERE source=? AND ref=?",
                                           (source, ref)):
            keep[h] = vec
        self.db.execute("DELETE FROM mem_chunks WHERE source=? AND ref=?", (source, ref))
        new_rows, to_embed = [], []
        for title, body in chunks:
            h = hashlib.sha256(f"{source}|{ref}|{title}|{body}".encode()).hexdigest()[:24]
            new_rows.append([source, ref, title, body, h, mtime, keep.get(h)])
            if keep.get(h) is None and self.embed:
                to_embed.append(len(new_rows) - 1)
        if to_embed:
            for i in range(0, len(to_embed), 64):
                batch = to_embed[i:i + 64]
                vecs = self.embed([f"{new_rows[j][2]}\n{new_rows[j][3]}"[:6000] for j in batch])
                for j, v in zip(batch, vecs):
                    new_rows[j][6] = _pack(v)
        self.db.executemany("INSERT OR IGNORE INTO mem_chunks (source,ref,title,text,hash,mtime,vec) "
                            "VALUES (?,?,?,?,?,?,?)", new_rows)
        return len(to_embed)

    def index_vault(self, root: Path) -> dict:
        root = Path(root)
        seen, changed, embedded = set(), 0, 0
        known = dict(self.db.execute("SELECT ref, MAX(mtime) FROM mem_chunks WHERE source='kb' GROUP BY ref"))
        for f in root.rglob("*.md"):
            if ".obsidian" in f.parts or ".git" in f.parts:
                continue
            ref = f.relative_to(root).as_posix()
            seen.add(ref)
            mtime = f.stat().st_mtime
            if known.get(ref) == mtime:
                continue
            chunks = [(h or f.stem, b) for h, b in
                      chunk_markdown(f.read_text(encoding="utf-8", errors="ignore"))]
            embedded += self._upsert("kb", ref, chunks, mtime)
            changed += 1
        removed = [r for r in known if r not in seen]
        for r in removed:
            self.db.execute("DELETE FROM mem_chunks WHERE source='kb' AND ref=?", (r,))
        self.db.commit()
        return {"files": len(seen), "changed": changed, "removed": len(removed), "embedded": embedded}

    def index_runs(self) -> int:
        """Finished agent answers become memory too ("what did Foreman tell me about X?")."""
        n = 0
        rows = self.db.execute("SELECT id, agent, input, output, updated FROM runs2 "
                               "WHERE status='done' AND output IS NOT NULL").fetchall() \
            if self.db.execute("SELECT 1 FROM sqlite_master WHERE name='runs2'").fetchone() else []
        indexed = {r for (r,) in self.db.execute("SELECT DISTINCT ref FROM mem_chunks WHERE source='run'")}
        for rid, agent, inp, out, updated in rows:
            if f"run:{rid}" in indexed or agent == "mcp_tool":
                continue
            self._upsert("run", f"run:{rid}", [(f"{agent}: {inp[:120]}", out[:4000])], updated)
            n += 1
        self.db.commit()
        return n

    # --- search ----------------------------------------------------------------------
    def _bm25(self, query: str, k: int) -> list[int]:
        terms = re.findall(r"\w+", query)
        if not terms:
            return []
        q = " OR ".join(f'"{t}"' for t in terms)
        return [r[0] for r in self.db.execute(
            "SELECT rowid FROM mem_fts WHERE mem_fts MATCH ? ORDER BY bm25(mem_fts, 2.0, 1.0) LIMIT ?",
            (q, k))]

    def _vector(self, query: str, k: int) -> list[int]:
        if not self.embed:
            return []
        q = _unpack(_pack(self.embed([query])[0]))
        scored = []
        for cid, blob in self.db.execute("SELECT id, vec FROM mem_chunks WHERE vec IS NOT NULL"):
            v = _unpack(blob)
            sim = sum(a * b for a, b in zip(q, v))                  # cosine (unit vectors)
            if sim >= MIN_SIM:
                scored.append((sim, cid))
        scored.sort(reverse=True)
        return [cid for _, cid in scored[:k]]

    def search(self, query: str, k: int = 6) -> list[Hit]:
        bm, vec = self._bm25(query, 30), self._vector(query, 30)
        fused: dict[int, float] = {}
        for ranking in (bm, vec):
            for rank, cid in enumerate(ranking):
                fused[cid] = fused.get(cid, 0.0) + 1.0 / (RRF_K + rank + 1)
        top = sorted(fused.items(), key=lambda x: -x[1])[:k]
        hits = []
        for cid, score in top:
            src, ref, title, text = self.db.execute(
                "SELECT source, ref, title, text FROM mem_chunks WHERE id=?", (cid,)).fetchone()
            via = "both" if cid in bm and cid in vec else ("bm25" if cid in bm else "vector")
            hits.append(Hit(ref, title, _snippet(text, query), src, round(score, 5), via, text))
        return hits

    def stats(self) -> dict:
        n, v = self.db.execute("SELECT COUNT(*), COUNT(vec) FROM mem_chunks").fetchone()
        docs = self.db.execute("SELECT COUNT(DISTINCT ref) FROM mem_chunks").fetchone()[0]
        return {"chunks": n, "with_vectors": v, "documents": docs}

    def tool(self) -> Tool:
        def run(query: str, k: int = 6) -> str:
            hits = self.search(query, int(k))
            # Agents get a passage, not a display snippet: a 220-char cut once hid the
            # actual fix from the model even though retrieval had ranked the right chunk.
            return "\n\n".join(f"[{h.ref} > {h.title}] ({h.via})\n{_snippet(h.text, query, 900)}"
                               for h in hits) or "(no matches in memory)"
        return Tool("memory_search",
                    "Hybrid search over the user's notes and past Foreman answers. Use for "
                    "'how did I fix X', past decisions, setup steps. Cite the [ref] you use.",
                    {"type": "object", "properties": {"query": {"type": "string"},
                                                      "k": {"type": "integer"}},
                     "required": ["query"]}, run)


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
    s = text[best_start:best_start + width].replace("\n", " ").strip()
    return ("..." if best_start else "") + s + ("..." if best_start + width < len(text) else "")
