"""The self-review fixes on Postgres (needs FOREMAN_TEST_PG_URL)."""

import os
import uuid

import pytest
from test_postgres import pg_url  # noqa: F401 - fixture: a throwaway database

from foreman import auth, memory
from foreman.dashboard import App
from foreman.db import has_index
from foreman.memory import Memory
from foreman.runtime import Runtime
from foreman.store import Store

pytestmark = pytest.mark.skipif(
    not os.environ.get("FOREMAN_TEST_PG_URL"), reason="FOREMAN_TEST_PG_URL not set"
)


def test_owners_signatures_and_pages_on_postgres(pg_url, tmp_path, monkeypatch):  # noqa: F811
    url, me = pg_url, f"alice-{uuid.uuid4().hex[:6]}"
    word = "zebra" + uuid.uuid4().hex[:6]
    with Store(url) as store:
        rt = Runtime(store.db)
        assert all(has_index(store.db, n) for n in ("run_owners_owner", "llm_calls_ts"))
        mem = Memory(store.db, lambda texts: [[1.0, -1.0, 0.5] for _ in texts])
        rid = rt.create("ask", "q", owner=me)
        rt.execute(rid, lambda ctx: f"{word} of alice")
        mem.index_runs()
        for limit in (memory.EXACT_LIMIT, 0):  # exact, then by signature
            monkeypatch.setattr(memory, "EXACT_LIMIT", limit)
            # `via` is "both" only if keywords and vectors each found it
            found = [h for h in mem.search(word, 50, owner=me) if h.ref == f"run:{rid}"]
            assert [h.via for h in found] == ["both"]
            assert not any(h.ref == f"run:{rid}" for h in mem.search(word, 50, owner="bob"))
        for i in range(3):
            asked = rt.create("x", "y", owner=me)
            rt.execute(asked, lambda ctx, i=i: str(ctx.approval("t", {"i": i})))
        assert rt.pending_count(me) == 3
        users = auth.AuthStore(store.db, may_use=lambda claims: claims["sub"] != me)
        users.ensure_schema(store.db)
        users.upsert_user(me, "a@x.com", email_verified=True)
        assert users.token_lookup(users.token_create(me, "ci")[0]) is None
    app = App(url, tmp_path)
    assert [a["args"]["i"] for a in app.approvals(me, limit=2, offset=1)] == [1, 2]
    assert app.interrupted(me, limit=2) == [] and app.version(me) != app.version("nobody")
