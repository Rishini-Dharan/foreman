"""Keyword search on Postgres (needs FOREMAN_TEST_PG_URL)."""

import os

import pytest
from test_postgres import pg_url  # noqa: F401 - fixture: a throwaway database

from foreman.memory import Memory
from foreman.store import Store

pytestmark = pytest.mark.skipif(
    not os.environ.get("FOREMAN_TEST_PG_URL"), reason="FOREMAN_TEST_PG_URL not set"
)

NOTES = {
    "redis.md": "# Redis\nThe worker failed with a connection timeout; raise tcp_keepalive.",
    "jira.md": "# Tickets\nCPD-142 tracks the timeout in db_shim.py and the timeout in tests.",
    "deploy.md": "# Deploying\nRun the migration, then restart the service. Watch for a timeout.",
    "food.md": "# Banana bread\nThree bananas, flour, sugar. Un café après.",
}


@pytest.fixture
def mem(pg_url, tmp_path):  # noqa: F811
    for name, text in NOTES.items():
        (tmp_path / name).write_text(text, encoding="utf-8")
    with Store(pg_url) as s:
        m = Memory(s.db)
        m.index_vault(tmp_path)
        yield m


@pytest.mark.parametrize(
    "query, ref",
    [
        ("CPD-142", "jira.md"),
        ("db_shim.py", "jira.md"),
        ("tcp_keepalive", "redis.md"),
        ("deploy", "deploy.md"),  # stemming, title match
        ("café", "food.md"),
        ("redis timeout", "redis.md"),  # the rare word outweighs the common one
        ("where is the banana recipe?", "food.md"),
    ],
)
def test_keyword_search_finds_the_note(mem, query, ref):
    hits = mem.search(query)
    assert hits and hits[0].ref == ref and hits[0].via == "bm25"


@pytest.mark.parametrize(
    "query", ["", "???", "the and of", "zzzunknown", "a:* & !b | (", "%s ' \\"]
)
def test_queries_without_a_match_are_empty_not_errors(mem, query):
    assert mem.search(query) == []
    assert mem.stats()["chunks"] == len(NOTES)  # the connection is still usable


def test_changed_and_removed_notes_leave_the_index(mem, tmp_path):
    (tmp_path / "redis.md").write_text("# Redis\nnow about valkey", encoding="utf-8")
    os.utime(tmp_path / "redis.md", (1, 1))
    (tmp_path / "food.md").unlink()
    mem.index_vault(tmp_path)
    assert mem.search("keepalive") == [] and mem.search("banana") == []
    assert mem.search("valkey")[0].ref == "redis.md"


def test_an_index_from_before_keyword_search_is_upgraded_in_place(mem):
    mem.db.execute("ALTER TABLE mem_chunks DROP COLUMN fts")
    mem.db.commit()
    assert Memory(mem.db).search("CPD-142")[0].ref == "jira.md"  # no re-index needed


def test_hybrid_search_reports_both(pg_url, tmp_path):  # noqa: F811
    (tmp_path / "a.md").write_text("# A\nredis timeout", encoding="utf-8")
    with Store(pg_url) as s:
        m = Memory(s.db, lambda texts: [[1.0, 0.0] for _ in texts])
        m.index_vault(tmp_path)
        assert {h.via for h in m.search("redis")} == {"both"}
