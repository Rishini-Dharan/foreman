"""Postgres regressions from the December 2026 bug sweep (need FOREMAN_TEST_PG_URL)."""

import os
import threading

import pytest
from test_postgres import pg_url  # noqa: F401 - fixture: a throwaway database

pytestmark = pytest.mark.skipif(
    not os.environ.get("FOREMAN_TEST_PG_URL"), reason="FOREMAN_TEST_PG_URL not set"
)


def test_memory_works_on_postgres(pg_url, tmp_path):  # noqa: F811
    from foreman.memory import Memory
    from foreman.runtime import Runtime
    from foreman.store import Store

    (tmp_path / "a.md").write_text("# A\nredis timeout", encoding="utf-8")
    with Store(pg_url) as s:
        rt = Runtime(s.db)
        rt.execute(rt.create("ask", "q"), lambda ctx: "an answer")
        mem = Memory(s.db, lambda texts: [[1.0, 0.0] for _ in texts])
        assert mem.index_vault(tmp_path)["embedded"] == 1
        assert mem.index_vault(tmp_path)["changed"] == 0
        assert mem.index_runs() == 1
        for _ in range(2):  # the second search reads the query cache
            assert {h.via for h in mem.search("redis")} == {"both", "vector"}
        assert mem.stats()["cached_query_vectors"] == 1
        Memory(s.db)  # reopening an existing index


def test_memory_schema_upgrade_on_postgres(pg_url, tmp_path):  # noqa: F811
    from foreman.memory import Memory
    from foreman.store import Store

    (tmp_path / "a.md").write_text("# A\nredis timeout", encoding="utf-8")
    with Store(pg_url) as s:
        Memory(s.db).index_vault(tmp_path)
        s.db.execute("UPDATE mem_meta SET v='1' WHERE k='schema'")
        s.db.commit()
        assert Memory(s.db).stats()["chunks"] == 0  # an old index is rebuilt


def test_two_workers_never_claim_the_same_run(pg_url):  # noqa: F811
    from foreman.db import connect_db
    from foreman.runtime import Runtime

    a, b = Runtime(connect_db(pg_url)), Runtime(connect_db(pg_url))
    rid = a.create("ask", "q", queued=True)
    a.enqueue(rid)
    got = {}
    selected, commit = threading.Event(), a.db.commit

    def slow_commit():  # hold a's claim open until b has read the queue
        selected.set()
        threading.Event().wait(1.0)
        commit()

    a.db.commit = slow_commit
    t = threading.Thread(target=lambda: got.update(a=a.claim_next("a")))
    t.start()
    selected.wait(5)
    got["b"] = b.claim_next("b")
    t.join()
    a.db.commit = commit
    a.db.close()
    b.db.close()
    assert sorted(got.values(), key=str) == sorted([rid, None], key=str)
