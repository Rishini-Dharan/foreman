"""The December 2026 review fixes on Postgres. Skipped unless FOREMAN_TEST_PG_URL is set."""

from __future__ import annotations

import os
import threading

import pytest
from test_postgres import pg_url  # noqa: F401 - the fixture

from foreman import dashboard, worker
from foreman.db import connect_db, has_column
from foreman.runtime import ATTENTION, DONE, RUNNING, Runtime
from foreman.store import Store

pytestmark = pytest.mark.skipif(
    not os.environ.get("FOREMAN_TEST_PG_URL"), reason="FOREMAN_TEST_PG_URL not set"
)


def test_a_dead_write_is_found_and_settled(pg_url):  # noqa: F811
    with Store(pg_url) as store:
        rt = Runtime(store.db)
        rid = rt.create("ask", "q")

        def die():
            raise KeyboardInterrupt

        with pytest.raises(KeyboardInterrupt):
            rt.execute(rid, lambda ctx: ctx.step("tool", "w", {}, die, side_effect=True))
        rt.db.execute("UPDATE runs2 SET status=?, updated=0 WHERE id=?", (RUNNING, rid))
        rt.db.execute("DELETE FROM run_leases")
        rt.db.commit()
        assert rt.mark_stalled() == [rid] and rt.get(rid).status == ATTENTION
        rt.settle(rid, "yes")
        body = lambda ctx: ctx.step("tool", "w", {}, die, side_effect=True) or "ok"  # noqa: E731
        assert rt.execute(rid, body).status == DONE


def test_an_old_schema_is_upgraded_once(pg_url):  # noqa: F811
    with Store(pg_url) as store:
        Runtime(store.db)
        store.db.execute("ALTER TABLE steps DROP COLUMN writes")
        store.db.execute("ALTER TABLE approvals DROP COLUMN digest")
        store.db.commit()
        Runtime(store.db)
        assert has_column(store.db, "steps", "writes")
        assert has_column(store.db, "approvals", "digest")
        assert not has_column(store.db, "nope", "x")


def test_opening_a_runtime_does_not_wait_for_another_transaction(pg_url):  # noqa: F811
    with Store(pg_url) as store:
        rt = Runtime(store.db)
        rt.create("ask", "q")
        store.db.execute("SELECT * FROM approvals").fetchall()  # an open transaction
        opened = threading.Event()

        def second():
            db = connect_db(pg_url)
            Runtime(db)
            db.close()
            opened.set()

        t = threading.Thread(target=second, daemon=True)
        t.start()
        ok = opened.wait(10)
        store.db.commit()
        t.join(10)
        assert ok


def test_the_page_notices_a_step_after_ten_pages_of_rows(pg_url, tmp_path):  # noqa: F811
    """Row positions compare as text there: '(0,9)' is more than '(0,10)'."""
    app = dashboard.App(pg_url, tmp_path)
    with Store(pg_url) as store:
        rt, seen = Runtime(store.db), []

        def body(ctx):
            for i in range(25):
                ctx.step("tool", "t", {"i": i, "pad": "x" * 900}, lambda: "ok")
                seen.append(app.version())
            return "done"

        rt.execute(rt.create("ask", "q"), body)
    assert len(set(seen)) == 25


def test_a_worker_reconnects_after_the_server_dropped_it(pg_url, capsys):  # noqa: F811
    with Store(pg_url) as store:
        rt = Runtime(store.db)
        stop, done = threading.Event(), []

        def run(rid):
            done.append(rid)
            stop.set()
            return "done"

        t = threading.Thread(
            target=worker.serve, args=(pg_url, run), kwargs={"poll": 0.1, "stop": stop}
        )
        t.start()
        stop.wait(1.5)
        store.db.execute(
            "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
            "WHERE datname=current_database() AND pid<>pg_backend_pid()"
        )
        store.db.commit()
        rid = rt.create("ask", "q", queued=True)
        rt.enqueue(rid)
        ok = stop.wait(20)
        stop.set()
        t.join(10)
    assert ok and done == [rid]
    assert "database error" in capsys.readouterr().err
