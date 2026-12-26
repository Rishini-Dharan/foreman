"""Findings of the second self-review that need Postgres."""

import os
import uuid
from urllib.parse import urlsplit, urlunsplit

import pytest

pytestmark = pytest.mark.skipif(
    not os.environ.get("FOREMAN_TEST_PG_URL"), reason="FOREMAN_TEST_PG_URL not set"
)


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


def test_user_tokens_work_again_after_a_database_restart(pg_url):
    import psycopg
    from test_second_review import _ping

    from foreman import auth, config, policy
    from foreman.mcp_server import Server, serve_http
    from foreman.runtime import Runtime
    from foreman.store import Store

    cfg = config.Config(db_url=pg_url)
    with Store(cfg.db_target) as store:
        auth.AuthStore.ensure_schema(store.db)
        token = auth.AuthStore(store.db).token_create("alice", "ci")[0]
        srv = Server([], Runtime(store.db), policy.Policy())
        httpd = serve_http(srv, port=0, auth=auth.token_store(cfg))
        try:
            port = httpd.server_address[1]
            assert (_ping(port, token), _ping(port, "fm_x.wrong")) == (200, 403)
            others = (
                "FROM pg_stat_activity WHERE datname=current_database() AND pid<>pg_backend_pid()"
            )
            with psycopg.connect(pg_url, autocommit=True) as c:
                c.execute(f"SELECT pg_terminate_backend(pid) {others}")
            assert _ping(port, token) == 200
        finally:
            httpd.shutdown()
            httpd.server_close()


def test_prune_leaves_answers_with_their_owner_on_postgres(pg_url):
    from foreman.maintenance import prune
    from foreman.memory import Memory
    from foreman.runtime import Runtime
    from foreman.store import Store

    with Store(pg_url) as store:
        rt = Runtime(store.db, clock=lambda: 1000.0)
        hers, mine = rt.create("ask", "q", owner="alice"), rt.create("ask", "q")
        for rid in (hers, mine):
            rt.execute(rid, lambda ctx: "zebra")
        mem = Memory(store.db, operator="boss")
        mem.index_runs()
        assert prune(store.db, 1)["runs"] == 2
        found = {o: [h.ref for h in mem.search("zebra", owner=o)] for o in ("alice", "boss", "bob")}
        assert found == {"alice": [f"run:{hers}"], "boss": [f"run:{mine}"], "bob": []}
