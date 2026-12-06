"""Postgres backend tests. Skipped unless FOREMAN_TEST_PG_URL is set (CI sets it).

Each test gets a throwaway database so the suites stay independent.
"""

import os
import uuid
from urllib.parse import urlsplit, urlunsplit

import pytest

pytestmark = pytest.mark.skipif(not os.environ.get("FOREMAN_TEST_PG_URL"),
                                reason="FOREMAN_TEST_PG_URL not set")


@pytest.fixture
def pg_url():
    psycopg = pytest.importorskip("psycopg")
    base = os.environ["FOREMAN_TEST_PG_URL"]
    name = f"foreman_t_{uuid.uuid4().hex[:12]}"
    admin = urlunsplit(urlsplit(base)._replace(path="/postgres"))
    with psycopg.connect(admin, autocommit=True) as c:
        c.execute(f'CREATE DATABASE "{name}"')
    url = urlunsplit(urlsplit(base)._replace(path=f"/{name}"))
    yield url
    with psycopg.connect(admin, autocommit=True) as c:
        c.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')


def test_runtime_execute_and_replay_on_postgres(pg_url):
    from foreman.db import connect_db
    from foreman.runtime import DONE, Runtime

    rt = Runtime(connect_db(pg_url))
    rid = rt.create("t", "in")
    calls = []
    body = lambda ctx: ctx.step("tool", "a", {}, lambda: calls.append(1) or "x")  # noqa: E731
    assert rt.execute(rid, body).status == DONE
    assert rt.execute(rid, body).status == DONE and calls == [1]   # replayed, not re-run
    rt.db.close()


def test_lease_and_queue_claim_on_postgres(pg_url):
    from foreman.db import connect_db
    from foreman.runtime import WAITING, Runtime

    a = Runtime(connect_db(pg_url))
    b = Runtime(connect_db(pg_url))
    rid = a.create("t", "in", queued=True)
    a.enqueue(rid)
    a._set(rid, WAITING, error="x")
    assert a._try_acquire_lease(rid, "owner-a") is True
    assert b._try_acquire_lease(rid, "owner-b") is False   # lease excludes the second holder
    a._release_lease(rid, "owner-a")
    assert b.claim_next("w-b") == rid                       # queue claim still works
    assert a.claim_next("w-a") is None
    a.db.close()
    b.db.close()


def test_store_on_postgres(pg_url):
    from foreman.store import Store

    s = Store(pg_url)
    s.log_call(provider="p", model="m", ok=1, latency_ms=10, prompt_tokens=1,
               completion_tokens=1, cost_usd=0.001, cached=0, error=None)
    s.cache_put("k", {"v": 1})
    assert s.cache_get("k", 60) == {"v": 1}
    rid = s.log_run("ask", "q", "out", [], True)
    assert isinstance(rid, int) and rid > 0                 # SERIAL + RETURNING id
    assert s.alert_is_new("k1", "t") is True
    assert s.alert_is_new("k1", "t") is False               # INSERT OR IGNORE semantics
    s.cache_put("k", {"v": 2})                              # INSERT OR REPLACE semantics
    assert s.cache_get("k", 60) == {"v": 2}
    assert s.stats()[0][0] == "p"
    s.close()


def test_dashboard_summary_on_postgres(pg_url, tmp_path):
    from foreman.dashboard import App
    from foreman.db import connect_db
    from foreman.runtime import Runtime

    app = App(pg_url, tmp_path, lambda rid: None)
    rt = Runtime(connect_db(pg_url))
    rid = rt.create("t", "in")
    rt.execute(rid, lambda ctx: "ok")
    summary = app.summary()
    assert summary["runs_today"] == 1 and summary["pending"] == 0
    assert app.version()  # SSE change detector works over the shim too
    rt.db.close()
