import os

import pytest

from foreman.runtime import DONE, Runtime
from foreman.store import Store

PG_URL = os.environ.get("FOREMAN_TEST_PG_URL")


@pytest.mark.skipif(not PG_URL, reason="FOREMAN_TEST_PG_URL not set")
def test_store_roundtrip_on_postgres():
    s = Store(PG_URL)
    try:
        s.cache_put("pg-key", {"content": "v"})
        assert s.cache_get("pg-key", ttl_s=60) == {"content": "v"}

        assert s.alert_is_new("pg-alert", "t") is True
        assert s.alert_is_new("pg-alert", "t") is False

        s.log_run("standup", "in", "out", [{"tool": "x"}], True)
        runs = s.recent_runs()
        assert runs
        assert runs[0][2] == "standup"
    finally:
        s.db.close()


@pytest.mark.skipif(not PG_URL, reason="FOREMAN_TEST_PG_URL not set")
def test_runtime_executes_on_postgres():
    s = Store(PG_URL)
    try:
        rt = Runtime(s.db)
        rid = rt.create("ask", "hello")
        info = rt.execute(rid, lambda ctx: "ok")
        assert info.status == DONE
        assert info.output == "ok"
        got = rt.get(rid)
        assert got.status == DONE
    finally:
        s.db.close()
