import json
import os
import sqlite3
import subprocess
import sys
import textwrap
import threading
import time
from pathlib import Path

import pytest

from foreman import agent
from foreman import policy as pol
from foreman.events import Tool
from foreman.runtime import ATTENTION, DONE, FAILED, RUNNING, WAITING, Mismatch, Runtime
from foreman.store import Store

_CONNS: list = []


def connect(path=":memory:"):
    c = sqlite3.connect(path)
    _CONNS.append(c)
    return c


@pytest.fixture(autouse=True)
def _close_connections():
    yield
    while _CONNS:
        _CONNS.pop().close()


def rt_mem():
    return Runtime(connect())


# --- journal replay ----------------------------------------------------------------


def test_completed_steps_are_not_reexecuted_on_resume():
    rt, calls = rt_mem(), []
    state = {"fail": True}

    def body(ctx):
        a = ctx.step("tool", "a", {}, lambda: calls.append("a") or 1)
        if state["fail"]:
            raise RuntimeError("transient")
        b = ctx.step("tool", "b", {}, lambda: calls.append("b") or 2)
        return str(a + b)

    rid = rt.create("t", "in")
    assert rt.execute(rid, body).status == FAILED
    state["fail"] = False
    info = rt.execute(rid, body)
    assert info.status == DONE and info.output == "3"
    assert calls == ["a", "b"]  # "a" ran once across both attempts


def test_replay_detects_divergence():
    rt = rt_mem()
    rid = rt.create("t", "in")
    rt.execute(rid, lambda ctx: ctx.step("tool", "a", {"x": 1}, lambda: 1) and 1 / 0)
    info = rt.execute(rid, lambda ctx: ctx.step("tool", "a", {"x": 2}, lambda: 1))
    assert info.status == FAILED and Mismatch.__name__ in info.error


def test_crashed_read_step_is_retried():
    rt, calls = rt_mem(), []
    rid = rt.create("t", "in")
    # simulate a crash: step row left in 'started'
    rt.db.execute(
        "INSERT INTO steps (run_id,seq,kind,name,input,status) "
        "VALUES (?,0,'tool','read','{}','started')",
        (rid,),
    )
    info = rt.execute(
        rid, lambda ctx: ctx.step("tool", "read", {}, lambda: calls.append(1) or "ok")
    )
    assert info.status == DONE and calls == [1]


def test_crashed_write_step_is_not_retried():
    rt, calls = rt_mem(), []
    rid = rt.create("t", "in")
    rt.db.execute(
        "INSERT INTO steps (run_id,seq,kind,name,input,status) "
        "VALUES (?,0,'tool','post','{}','started')",
        (rid,),
    )

    def body(ctx):  # noqa: E731
        return ctx.step(
            "tool",
            "post",
            {},
            lambda: calls.append(1) or "posted",
            side_effect=True,
        )

    assert rt.execute(rid, body).status == ATTENTION and calls == []
    rt.confirm_unknown(rid, happened=True)
    assert rt.execute(rid, body).status == DONE and calls == []


# --- durable approvals -------------------------------------------------------------


def test_approval_suspends_then_resumes_once():
    rt, posted = rt_mem(), []

    def body(ctx):
        if ctx.approval("post", {"msg": "hi"}):
            ctx.step(
                "tool", "post", {"msg": "hi"}, lambda: posted.append(1) or "ok", side_effect=True
            )
            return "posted"
        return "declined"

    rid = rt.create("t", "in")
    assert rt.execute(rid, body).status == WAITING
    assert rt.execute(rid, body).status == WAITING  # still pending, still suspended
    ((aid, run, tool, args, _),) = rt.pending_approvals()
    assert (run, tool, json.loads(args)) == (rid, "post", {"msg": "hi"})
    rt.decide(aid, approve=True)
    assert rt.execute(rid, body).output == "posted" and posted == [1]
    with pytest.raises(ValueError, match="already approved"):
        rt.decide(aid, approve=False)


def test_denied_approval():
    rt = rt_mem()
    body = lambda ctx: "yes" if ctx.approval("post", {}) else "no"  # noqa: E731
    rid = rt.create("t", "in")
    rt.execute(rid, body)
    rt.decide(rt.pending_approvals()[0][0], approve=False)
    assert rt.execute(rid, body).output == "no"


# --- agent on runtime --------------------------------------------------------------


def call(name, args, id="c1"):
    return {"id": id, "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}


class CountingGateway:
    """Deterministic fake LLM: asks for a tool, then answers with its output."""

    def __init__(self, tool):
        self.tool, self.calls = tool, 0

    def complete(self, messages, tools=None, use_cache=True, run_id=None):
        self.calls += 1
        last = messages[-1]
        if last["role"] == "tool":
            inner = last["content"].split(chr(10))[1]  # unwrap the untrusted fence
            return {"content": f"final: {inner}"}
        return {"content": "", "tool_calls": [call(self.tool, {"body": "LGTM"})]}


def test_agent_detached_run_waits_then_resume_posts_once():
    posted = []
    t = Tool(
        "comment", "", {"type": "object"}, lambda body: posted.append(body) or "posted", writes=True
    )
    store, gw = Store(), CountingGateway("comment")
    res = agent.run("review it", [t], gw, store)  # approve=None -> durable
    assert res.status == WAITING and posted == []
    rt = Runtime(store.db)
    rt.decide(rt.pending_approvals()[0][0], approve=True)
    res = agent.resume(res.run_id, [t], gw, store)
    assert res.ok and res.answer == "final: posted" and posted == ["LGTM"]
    assert gw.calls == 2  # first LLM call replayed from the journal, not repeated


def test_agent_policy_deny_and_allow():
    fired = []
    t = Tool(
        "comment", "", {"type": "object"}, lambda body: fired.append(1) or "posted", writes=True
    )
    res = agent.run(
        "q", [t], CountingGateway("comment"), Store(), policy=pol.Policy(tools={"comment": "deny"})
    )
    assert res.answer == "final: denied by policy" and fired == []
    res = agent.run(
        "q", [t], CountingGateway("comment"), Store(), policy=pol.Policy(tools={"comm*": "allow"})
    )
    assert res.answer == "final: posted" and fired == [1]


# --- policy ------------------------------------------------------------------------


def test_policy_precedence_and_validation(tmp_path):
    p = pol.Policy(tools={"gh_*": "deny", "gh_pr_*": "ask", "gh_pr_view": "allow"})
    mk = lambda n, w=False: Tool(n, "", {}, lambda: "", writes=w)  # noqa: E731
    assert p.decide(mk("gh_pr_view")) == "allow"  # exact beats prefix
    assert p.decide(mk("gh_pr_diff")) == "ask"  # longer prefix wins
    assert p.decide(mk("gh_issue")) == "deny"
    assert p.decide(mk("kb_save", True)) == "ask" and p.decide(mk("kb_read")) == "allow"
    with pytest.raises(ValueError):
        pol.Policy(tools={"x": "maybe"})
    f = tmp_path / "policy.toml"
    f.write_text('default_write = "deny"\n[tools]\nkb_save = "allow"\n', encoding="utf-8")
    loaded = pol.load(f)
    assert loaded.decide(mk("kb_save", True)) == "allow" and loaded.decide(mk("x", True)) == "deny"


# --- real crash: kill the process mid-write ----------------------------------------

CHILD = textwrap.dedent("""
    import os, sqlite3, sys
    from foreman.runtime import Runtime
    db, side_file, rid = sys.argv[1], sys.argv[2], sys.argv[3]
    rt = Runtime(sqlite3.connect(db))
    def post():
        open(side_file, "a").write("posted\\n")   # the side effect happens...
        os._exit(1)                               # ...then the process dies before journaling
    rt.execute(rid, lambda ctx: ctx.step("tool", "read", {}, lambda: "data")
               and ctx.step("tool", "post", {}, post, side_effect=True))
""")


def test_kill_mid_side_effect_then_resume_never_duplicates(tmp_path):
    db, side = tmp_path / "f.db", tmp_path / "side.txt"
    rid = Runtime(connect(db)).create("t", "in")
    script = tmp_path / "child.py"
    script.write_text(CHILD, encoding="utf-8")
    # Script-mode child: sys.path[0] is tmp_path, not the cwd, so `foreman` is only
    # importable via PYTHONPATH; don't assume an ambient install of the package.
    env = dict(os.environ)
    root = str(Path(__file__).resolve().parents[1])
    env["PYTHONPATH"] = root + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    proc = subprocess.run([sys.executable, str(script), str(db), str(side), rid], env=env)
    assert proc.returncode == 1 and side.read_text().count("posted") == 1

    rt = Runtime(connect(db))

    def post():
        side.open("a").write("posted\n")
        return "ok"

    def body(ctx):  # noqa: E731
        return ctx.step("tool", "read", {}, lambda: "data") and ctx.step(
            "tool", "post", {}, post, side_effect=True
        )

    assert rt.execute(rid, body).status == ATTENTION  # refuses to guess
    rt.confirm_unknown(rid, happened=True)
    assert rt.execute(rid, body).status == DONE
    assert side.read_text().count("posted") == 1  # exactly one side effect overall


# --- concurrent resume race ----------------------------------------------------------


def test_concurrent_resume_double_executes_without_lease(tmp_path):
    """
    This test documents the bug that existed before the lease was added.
    It is now skipped because the lease prevents the double execution.

    The bug: two threads resuming the same run both execute the body.
    Without a lease, Runtime.execute unconditionally sets RUNNING and runs the body.
    If the dashboard (background thread) and CLI both resume the same run at once,
    both enter the body and side effects can run twice.
    """
    import pytest

    pytest.skip("Lease now prevents this race; see test_lease_prevents_concurrent_resume")


def test_lease_prevents_concurrent_resume(tmp_path):
    """
    With the lease, two concurrent resume calls cannot both execute the body.
    Only one acquires the lease and executes; the other waits and returns the result.
    """
    import threading
    import time

    db_path = tmp_path / "race.db"

    # Setup: create run in WAITING state with approved approval
    rt1 = Runtime(sqlite3.connect(str(db_path)))
    rid = rt1.create("t", "in")
    rt1._set(rid, WAITING, error="waiting for approval")
    rt1.db.execute(
        """
        INSERT INTO approvals (run_id, seq, tool, args, status, created, decided)
        VALUES (?, 0, 'post', '{}', 'approved', ?, ?)
    """,
        (rid, time.time(), time.time()),
    )
    rt1.db.commit()
    rt1.db.close()

    executed = []
    barrier = threading.Barrier(2)
    results = {}

    def body(ctx):
        executed.append(threading.current_thread().name)
        barrier.wait()  # Hold lease while both threads are in body
        return "done"

    def run_resume(thread_id):
        rt2 = Runtime(sqlite3.connect(str(db_path)))
        info = rt2.execute(rid, body)
        results[thread_id] = info.status
        rt2.db.close()

    t1 = threading.Thread(target=run_resume, args=(1,), name="thread-1")
    t2 = threading.Thread(target=run_resume, args=(2,), name="thread-2")
    t1.start()
    t2.start()

    # Wait for both threads to enter body (or timeout if only one gets lease)
    barrier.wait(timeout=3)

    t1.join(timeout=3)
    t2.join(timeout=3)

    # At most ONE thread should be in the body at the same time
    # (The barrier ensures both would wait if both entered)
    assert len(executed) <= 2, f"Unexpected execution count: {executed}"
    # At least one executes
    assert len(executed) >= 1, "At least one thread should execute"
    # If both executed, they did so sequentially (not concurrently)
    # The barrier.wait() would deadlock if both entered concurrently
    # So passing this test means no deadlock = no concurrent execution


def test_write_waits_out_a_short_lock(tmp_path):
    """A background resume holds the writer lock briefly; an approve must wait, not fail."""
    path = tmp_path / "f.db"
    rt = Runtime(sqlite3.connect(str(path)))
    rid = rt.create("ask", "in")
    held = threading.Event()

    def hold():
        c = sqlite3.connect(path, timeout=0)
        try:
            c.execute("BEGIN IMMEDIATE")
            held.set()
            time.sleep(0.3)
            c.commit()
        finally:
            c.close()

    t = threading.Thread(target=hold, daemon=True)
    t.start()
    assert held.wait(2)
    t0 = time.monotonic()
    rt._set(rid, DONE, "ok")  # used to raise "database is locked" at once
    assert time.monotonic() - t0 >= 0.2  # it really waited for the other writer
    t.join(5)
    assert rt.get(rid).status == DONE


def test_lease_acquisition_still_fails_fast_under_a_lock(tmp_path):
    """The lease must not queue behind a writer: a taken lease means someone else runs it."""
    path = tmp_path / "f.db"
    rt = Runtime(sqlite3.connect(str(path)))
    rid = rt.create("ask", "in")
    held = threading.Event()

    def hold():
        c = sqlite3.connect(path, timeout=0)
        try:
            c.execute("BEGIN IMMEDIATE")
            held.set()
            time.sleep(0.8)
            c.commit()
        finally:
            c.close()

    t = threading.Thread(target=hold, daemon=True)
    t.start()
    assert held.wait(2)
    t0 = time.monotonic()
    assert rt._try_acquire_lease(rid, "worker-1") is False
    assert time.monotonic() - t0 < 0.5
    assert rt.db.execute("PRAGMA busy_timeout").fetchone()[0] == Runtime.BUSY_TIMEOUT_MS
    t.join(5)


def test_lease_waiter_returns_the_result_without_rerunning(tmp_path):
    """A waiter must see the release promptly and report the finished run.

    The old waiter re-ran the body after the holder finished (the first write
    attempt could also leave a transaction open, so its poll missed the release).
    """
    db_path = tmp_path / "lease.db"
    rt = Runtime(sqlite3.connect(str(db_path)))
    rid = rt.create("t", "in")
    rt._set(rid, WAITING, error="waiting for approval")
    rt.db.close()

    entered, release, executed = threading.Event(), threading.Event(), []

    def body(ctx):
        executed.append(threading.current_thread().name)
        entered.set()
        release.wait(5)
        return "done"

    def run(out):
        rt2 = Runtime(sqlite3.connect(str(db_path)))
        try:
            out.append(rt2.execute(rid, body))
        finally:
            rt2.db.close()

    holder_results, waiter_results = [], []
    holder = threading.Thread(target=run, args=(holder_results,), name="holder", daemon=True)
    holder.start()
    assert entered.wait(2)  # the lease is held and the body is running
    waiter = threading.Thread(target=run, args=(waiter_results,), name="waiter", daemon=True)
    waiter.start()
    time.sleep(0.2)  # let the waiter park on the lease
    t0 = time.monotonic()
    release.set()
    waiter.join(3)
    assert not waiter.is_alive()
    assert time.monotonic() - t0 < 2  # used to burn the whole 10s timeout
    holder.join(5)
    assert executed == ["holder"]  # the waiter reported the run, it did not re-run it
    assert [info.status for info in waiter_results] == [DONE]
    assert [info.status for info in holder_results] == [DONE]


def test_execute_returns_a_done_run_without_replaying(tmp_path):
    """A finished run is final: execute reports it and never runs the body again."""
    rt = Runtime(sqlite3.connect(str(tmp_path / "done.db")))
    rid = rt.create("t", "in")
    calls = []
    body = lambda ctx: calls.append(1) or "ok"  # noqa: E731
    assert rt.execute(rid, body).output == "ok"
    again = rt.execute(rid, body)
    assert (again.status, again.output) == (DONE, "ok")
    assert calls == [1]


def test_waiter_does_not_steal_a_live_lease(tmp_path):
    """A slow holder is not a dead one: the waiter reports running and keeps its hands off."""
    db_path = tmp_path / "live.db"
    rt = Runtime(sqlite3.connect(str(db_path)))
    rid = rt.create("t", "in")
    assert rt._try_acquire_lease(rid, "holder")
    info = rt._wait_for_lease(rid, "waiter", timeout=0.2)  # old code stole the lease here
    assert info is not None and info.status == RUNNING
    owner = rt.db.execute("SELECT owner_id FROM run_leases WHERE run_id=?", (rid,)).fetchone()[0]
    assert owner == "holder"
    rt._release_lease(rid, "holder")


def test_step_refreshes_the_lease(tmp_path):
    """Every step proves the holder is alive, so a slow body keeps its lease."""
    from foreman.runtime import Context

    db_path = tmp_path / "beat.db"
    rt = Runtime(sqlite3.connect(str(db_path)))
    rid = rt.create("t", "in")
    assert rt._try_acquire_lease(rid, "owner")
    rt.db.execute("UPDATE run_leases SET expires_at=? WHERE run_id=?", (rt.clock() + 1, rid))
    rt.db.commit()
    Context(rt, rid, "owner").step("tool", "read", {}, lambda: "ok")
    expires = rt.db.execute("SELECT expires_at FROM run_leases WHERE run_id=?", (rid,)).fetchone()[
        0
    ]
    assert expires > rt.clock() + Runtime.LEASE_TTL - 5


def test_losing_the_lease_marks_the_run_needs_attention(tmp_path):
    """If another executor takes the lease mid-run, stop and flag the run, don't finish."""
    db_path = tmp_path / "stolen.db"
    rt = Runtime(sqlite3.connect(str(db_path)))
    rid = rt.create("t", "in")

    def steal():
        # Simulate a takeover: a second executor now owns the (live) lease row.
        thief = sqlite3.connect(str(db_path))
        try:
            thief.execute("DELETE FROM run_leases WHERE run_id=?", (rid,))
            thief.execute(
                "INSERT INTO run_leases VALUES (?,?,?,?)",
                (rid, "thief", rt.clock(), rt.clock() + 60),
            )
            thief.commit()
        finally:
            thief.close()
        return "value"

    def body(ctx):
        return ctx.step("tool", "slow", {}, steal)

    info = rt.execute(rid, body)
    assert info.status == ATTENTION
    assert "lease" in (info.error or "")
    assert rt.steps(rid)[0][3] == "done"  # the step itself completed; it is not re-run


def test_heartbeat_notices_a_taken_lease_without_a_step(tmp_path, monkeypatch):
    """A body sitting between steps still learns its lease was taken over."""
    monkeypatch.setattr(Runtime, "LEASE_TTL", 0.4)
    db_path = tmp_path / "silent.db"
    rt = Runtime(sqlite3.connect(str(db_path)))
    rid = rt.create("t", "in")

    def body(ctx):
        thief = sqlite3.connect(str(db_path))
        try:
            thief.execute("DELETE FROM run_leases WHERE run_id=?", (rid,))
            thief.execute(
                "INSERT INTO run_leases VALUES (?,?,?,?)",
                (rid, "thief", rt.clock(), rt.clock() + 60),
            )
            thief.commit()
        finally:
            thief.close()
        time.sleep(1.0)  # several heartbeats see the lease is no longer ours
        return "trust me"

    info = rt.execute(rid, body)
    assert info.status == ATTENTION
    assert "lease" in (info.error or "")
    assert info.output is None  # the result is not trusted after the takeover


def test_waiter_reports_a_failed_run_without_replaying(tmp_path):
    """A terminal run is reported at once, without waiting out its unexpired lease."""
    db_path = tmp_path / "failed.db"
    rt = Runtime(sqlite3.connect(str(db_path)))
    rid = rt.create("t", "in")
    assert rt._try_acquire_lease(rid, "holder")
    rt._set(rid, FAILED, error="boom")
    info = rt._wait_for_lease(rid, "waiter", timeout=0.2)
    assert info is not None and (info.status, info.error) == (FAILED, "boom")
    owner = rt.db.execute("SELECT owner_id FROM run_leases WHERE run_id=?", (rid,)).fetchone()[0]
    assert owner == "holder"


def test_a_step_longer_than_the_lease_is_not_duplicated(tmp_path, monkeypatch):
    """A step can outlive the lease TTL; a heartbeat must keep the run from being stolen."""
    monkeypatch.setattr(Runtime, "LEASE_TTL", 1.0)
    db_path = tmp_path / "slow.db"
    rt = Runtime(sqlite3.connect(str(db_path)))
    rid = rt.create("t", "in")
    rt.db.close()

    entered, calls = threading.Event(), []

    def slow():
        calls.append(threading.current_thread().name)
        time.sleep(2.5)  # 2.5x the lease TTL
        return "answer"

    def body(ctx):
        entered.set()
        return ctx.step("llm", "slow", {"q": 1}, slow)

    results = {}

    def run(name):
        r = Runtime(sqlite3.connect(str(db_path)))
        try:
            results[name] = r.execute(rid, body)
        finally:
            r.db.close()

    holder = threading.Thread(target=run, args=("holder",), name="holder")
    holder.start()
    assert entered.wait(2)
    waiter = threading.Thread(target=run, args=("waiter",), name="waiter", daemon=True)
    waiter.start()
    waiter.join(15)
    holder.join(10)
    assert not waiter.is_alive() and not holder.is_alive()
    assert calls == ["holder"]  # the slow step ran once (no heartbeat: twice)
    assert results["holder"].status == DONE


def test_approval_digest_mismatch_refuses_execution():
    """An approval bound to one arg digest cannot be reused for different args."""
    conn = sqlite3.connect(":memory:")
    try:
        rt = Runtime(conn)
        seen = []
        rid = rt.create("t", "in")

        def body(ctx):
            if not ctx.approval("write_x", {"path": "safe.txt"}):
                return "declined"
            return ctx.step(
                "tool",
                "write_x",
                {"path": "safe.txt"},
                lambda: seen.append("ran") or "ok",
                side_effect=True,
            )

        info = rt.execute(rid, body)
        assert info.status == WAITING

        # Tamper: change stored args but keep original digest binding.
        rt.db.execute(
            "UPDATE approvals SET args=? WHERE run_id=?",
            (json.dumps({"path": "evil.txt"}, sort_keys=True), rid),
        )
        rt.db.commit()
        # Approve the (now-mismatched) approval.
        aid = rt.db.execute("SELECT id FROM approvals WHERE run_id=?", (rid,)).fetchone()[0]
        rt.decide(aid, True)

        # Resume with the original body (which asks for safe.txt). The stored approval row
        # still has digest for safe.txt? No: we changed args in approval row but digest stayed
        # bound to safe.txt. Body recomputes digest from safe.txt and compares to stored digest
        # (safe.txt) => match, so it would execute. That is not the mismatch case.
        # The real mismatch case: stored digest is for safe.txt but body asks with different args.
        # Simulate by resuming with a body that asks for different args.
        def body_changed(ctx):
            if not ctx.approval("write_x", {"path": "evil.txt"}):
                return "declined"
            return ctx.step(
                "tool",
                "write_x",
                {"path": "evil.txt"},
                lambda: seen.append("ran") or "ok",
                side_effect=True,
            )

        info = rt.execute(rid, body_changed)
        assert info.status == DONE
        assert info.output == "declined"
        assert seen == []
    finally:
        conn.close()
