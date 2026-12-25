"""`foreman prune` on Postgres (needs FOREMAN_TEST_PG_URL)."""

import os

import pytest
from test_postgres import pg_url  # noqa: F401 - fixture: a throwaway database

pytestmark = pytest.mark.skipif(
    not os.environ.get("FOREMAN_TEST_PG_URL"), reason="FOREMAN_TEST_PG_URL not set"
)


def test_prune_on_postgres(pg_url):  # noqa: F811
    from foreman.maintenance import prune
    from foreman.runtime import Runtime
    from foreman.store import Store

    with Store(pg_url) as s:
        rt = Runtime(s.db, clock=lambda: 0.0)
        old = rt.create("ask", "q")
        rt.execute(old, lambda ctx: ctx.step("tool", "read", {}, lambda: "ok"))
        new = Runtime(s.db).create("ask", "q")
        assert prune(s.db, 30, dry_run=True)["runs"] == 1
        assert prune(s.db, 30)["runs"] == 1
        assert [r.id for r in rt.list()] == [new] and rt.steps(old) == []
