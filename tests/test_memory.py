import sqlite3

import pytest

from foreman.memory import Memory, chunk_markdown

SYN = {
    "deploy": "ship",
    "ship": "ship",
    "release": "ship",
    "failing": "broken",
    "broken": "broken",
    "error": "broken",
    "redis": "cache",
    "cache": "cache",
    "timeout": "slow",
    "slow": "slow",
}


def fake_embed(calls):
    """Deterministic 'semantic' embedder: maps synonyms onto shared dimensions."""
    dims = sorted(set(SYN.values()))

    def embed(texts):
        calls.append(len(texts))
        out = []
        for t in texts:
            words = [SYN.get(w.strip(".,:!?").lower()) for w in t.split()]
            out.append([float(words.count(d)) + 0.001 for d in dims])
        return out

    return embed


@pytest.fixture
def db():
    c = sqlite3.connect(":memory:")
    yield c
    c.close()


def vault(tmp_path, files):
    for name, text in files.items():
        f = tmp_path / name
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(text, encoding="utf-8")
    return tmp_path


def test_chunking_drops_frontmatter_and_splits_long_sections():
    md = "---\ntags: [x]\n---\n# A\nshort\n## B\n" + ("para one. " * 30 + "\n\n") * 6
    chunks = chunk_markdown(md, max_chars=400)
    assert chunks[0] == ("A", "short") and "tags" not in chunks[0][1]
    assert all(h == "B" for h, _ in chunks[1:]) and all(len(b) <= 400 for _, b in chunks)


def test_bm25_only_finds_exact_terms(db, tmp_path):
    m = Memory(db, embed=None, per_doc=0)
    m.index_vault(
        vault(
            tmp_path,
            {
                "a.md": "# Fix\nEADDRINUSE on port 8765: kill the old process",
                "b.md": "# Other\nnothing relevant",
            },
        )
    )
    hits = m.search("EADDRINUSE")
    assert hits[0].ref == "a.md" and hits[0].via == "bm25" and m.stats()["with_vectors"] == 0


def test_vectors_find_paraphrase_bm25_cannot(db, tmp_path):
    m = Memory(db, embed=fake_embed([]), per_doc=0)
    m.index_vault(
        vault(
            tmp_path,
            {
                "r.md": "# Redis\nredis timeout raised to 5s",
                "d.md": "# Release\nrelease is broken on main",
            },
        )
    )
    hits = m.search("why does my deploy keep failing")  # no shared words with d.md
    assert hits[0].ref == "d.md" and hits[0].via == "vector"


def test_rrf_prefers_docs_both_retrievers_agree_on(db, tmp_path):
    m = Memory(db, embed=fake_embed([]), per_doc=0)
    m.index_vault(
        vault(
            tmp_path,
            {
                "both.md": "# Cache\nredis cache timeout fix",
                "kw.md": "# Notes\nredis mentioned once",
                "sem.md": "# Perf\nslow responses everywhere",
            },
        )
    )
    hits = m.search("redis timeout")
    assert hits[0].ref == "both.md" and hits[0].via == "both"


def test_incremental_reindex_embeds_only_changes_and_removes_deleted(db, tmp_path):
    calls = []
    m = Memory(db, embed=fake_embed(calls))
    v = vault(tmp_path, {"a.md": "# A\nredis", "b.md": "# B\nrelease"})
    assert m.index_vault(v)["embedded"] == 2
    assert m.index_vault(v) == {"files": 2, "changed": 0, "removed": 0, "embedded": 0}
    import os
    import time

    (v / "a.md").write_text("# A\nredis timeout", encoding="utf-8")
    os.utime(v / "a.md", (time.time() + 5, time.time() + 5))
    (v / "b.md").unlink()
    r = m.index_vault(v)
    assert r["changed"] == 1 and r["removed"] == 1 and r["embedded"] == 1
    assert {h.ref for h in m.search("release")} == set()


def test_runs_become_memory_once(db):
    from foreman.runtime import Runtime

    rt = Runtime(db)
    rid = rt.create("ask", "how do I rotate refresh tokens?")
    rt.execute(rid, lambda ctx: "Rotate on every use and revoke the family on reuse.")
    m = Memory(db)
    assert m.index_runs() == 1 and m.index_runs() == 0
    assert m.search("revoke family")[0].ref == f"run:{rid}"


def test_memory_tool_output_cites_refs(db, tmp_path):
    m = Memory(db)
    m.index_vault(vault(tmp_path, {"n/x.md": "# Gotcha\nfree Postgres expires after 30 days"}))
    out = m.tool().fn(query="postgres expires")
    assert out.startswith("[n/x.md > Gotcha] (bm25)") and "expires after 30 days" in out
    assert m.tool().fn(query="zzzz") == "(no matches in memory)"


def test_snippet_centres_on_densest_window():
    from foreman.memory import _snippet

    text = (
        "render "
        + "filler " * 80
        + "env-vars API accepts only literal value; fromDatabase refs rejected "
        + "tail " * 80
    )
    s = _snippet(text, "render env var fromDatabase", 200)
    assert "fromDatabase" in s and "env-vars" in s


def test_doc_context_uses_path_words_and_summary():
    from foreman.memory import doc_context

    text = (
        "---\nsummary: Prime - FAISS RAG over one book\n  with voice\ntags: [x]\n---\n# Prime\nbody"
    )
    ctx = doc_context("projects/prime-book-companion.md", text)
    assert (
        ctx.startswith("projects prime book companion:")
        and "FAISS RAG over one book with voice" in ctx
    )
    assert doc_context("n/x.md", "# Heading only\nbody") == "n x: Heading only"


def test_context_lets_bm25_find_a_fact_by_its_project(db, tmp_path):
    md = "---\nsummary: book companion assistant\n---\n## Facts\n- +0.15 lexical boost for Day N"
    m = Memory(db)
    m.index_vault(
        vault(tmp_path, {"projects/prime.md": md, "other.md": "# Other\nlexical analysis"})
    )
    assert m.search("book assistant boost")[0].ref == "projects/prime.md"
    assert (
        Memory(db, contextual=False).search("book assistant boost")[0].ref == "projects/prime.md"
    )  # same index


def test_bullet_aware_split_keeps_facts_whole():
    body = "## G\n" + "\n".join(f"- fact number {i} " + "x" * 80 for i in range(12))
    chunks = chunk_markdown(body, max_chars=300)
    assert all(b.startswith("- fact number") for _, b in chunks)


def test_per_doc_cap_diversifies_results(db, tmp_path):
    long = "# L\n" + "\n\n".join(f"## S{i}\nredis timeout detail {i}" for i in range(8))
    m = Memory(db, per_doc=2)
    m.index_vault(vault(tmp_path, {"long.md": long, "short.md": "# S\nredis timeout fix"}))
    refs = [h.ref for h in m.search("redis timeout", 6)]
    assert refs.count("long.md") == 2 and "short.md" in refs
    assert [h.ref for h in m.search("redis timeout", 6, per_doc=0)].count("long.md") > 2


def test_schema_migration_rebuilds_old_tables():
    import sqlite3

    c = sqlite3.connect(":memory:")
    c.executescript(
        "CREATE TABLE mem_chunks (id INTEGER PRIMARY KEY, source TEXT, ref TEXT, title TEXT, "
        "text TEXT, hash TEXT UNIQUE, mtime REAL, vec BLOB);"
        "INSERT INTO mem_chunks (source, ref, title, text, hash) VALUES ('kb','a.md','t','x','h');"
    )
    m = Memory(c)
    cols = [r[1] for r in c.execute("PRAGMA table_info(mem_chunks)")]
    assert "ctx" in cols and m.stats()["chunks"] == 0
    c.close()


def test_query_embedding_is_cached(db, tmp_path):
    calls = []
    m = Memory(db, embed=fake_embed(calls), per_doc=0)
    m.index_vault(vault(tmp_path, {"r.md": "# Redis\nredis timeout raised to 5s"}))
    calls.clear()
    first = m.search("why does my deploy keep failing")
    assert calls == [1]  # one paid call for the query
    second = m.search("why does my deploy keep failing")
    assert calls == [1]  # cached: no second call
    assert [h.ref for h in second] == [h.ref for h in first]
    m.search("redis timeout")  # a different query still embeds
    assert calls == [1, 1]
    assert m.stats()["cached_query_vectors"] == 2


def test_query_cache_survives_new_memory_instance(tmp_path):
    path = str(tmp_path / "m.db")
    calls = []
    c1 = sqlite3.connect(path)
    m1 = Memory(c1, embed=fake_embed(calls), per_doc=0)
    m1.index_vault(vault(tmp_path, {"r.md": "# Redis\nredis timeout raised to 5s"}))
    m1.search("deploy failing")
    c1.close()
    calls.clear()
    c2 = sqlite3.connect(path)
    Memory(c2, embed=fake_embed(calls), per_doc=0).search("deploy failing")
    assert calls == []  # disk cache hit across processes/instances
    c2.close()


def test_stale_dimension_vectors_are_skipped(db, tmp_path):
    from foreman.memory import _pack

    m = Memory(db, embed=fake_embed([]), per_doc=0)
    m.index_vault(vault(tmp_path, {"r.md": "# Redis\nredis timeout raised to 5s"}))
    # Simulate a model switch: chunk vectors keep the old dimension, queries use a new one.
    db.execute("UPDATE mem_chunks SET vec=?", (_pack([1.0, 0.0]),))
    db.commit()

    def embed2(texts):
        return [[1.0, 0.0, 0.0] for _ in texts]

    m2 = Memory(db, embed=embed2, per_doc=0)
    hits = m2.search("redis timeout")
    assert all(h.via == "bm25" for h in hits)  # vector path declined, BM25 still answers
