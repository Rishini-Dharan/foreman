"""`foreman confirm <run> retry`: the interrupted write never went out, so send it now."""

from __future__ import annotations

import sqlite3

import pytest

from foreman import cli
from foreman.errors import UserError
from foreman.runtime import ATTENTION, DONE, Runtime
from foreman.store import Store


def _body(calls, crash=False):
    def post():
        if crash:
            raise KeyboardInterrupt  # dies before the request left
        calls.append("post")
        return "ok"

    def body(ctx):
        ctx.step("llm", "think", {}, lambda: calls.append("think") or "plan")
        return ctx.step("tool", "post", {"n": 1}, post, side_effect=True)

    return body


def _interrupted(rt, calls):
    rid = rt.create("t", "in")
    with pytest.raises(KeyboardInterrupt):
        rt.execute(rid, _body(calls, crash=True))
    assert rt.execute(rid, _body(calls)).status == ATTENTION
    return rid


def test_retry_sends_the_interrupted_write_once():
    rt, calls = Runtime(sqlite3.connect(":memory:")), []
    rid = _interrupted(rt, calls)
    rt.retry_unknown(rid)
    assert rt.execute(rid, _body(calls)).status == DONE
    assert calls == ["think", "post"]  # the finished LLM step is not repeated


def test_a_retried_write_that_crashes_again_still_asks():
    rt, calls = Runtime(sqlite3.connect(":memory:")), []
    rid = _interrupted(rt, calls)
    rt.retry_unknown(rid)
    with pytest.raises(KeyboardInterrupt):
        rt.execute(rid, _body(calls, crash=True))
    assert rt.execute(rid, _body(calls)).status == ATTENTION
    assert calls == ["think"]


def test_retry_is_refused_while_the_write_may_still_be_running():
    rt, calls = Runtime(sqlite3.connect(":memory:")), []
    rid = rt.create("t", "in")

    def body(ctx):
        def post():
            with pytest.raises(UserError):
                rt.retry_unknown(rid)  # someone runs the command in another terminal
            calls.append("post")
            return "ok"

        return ctx.step("tool", "post", {}, post, side_effect=True)

    assert rt.execute(rid, body).status == DONE
    assert calls == ["post"]


def test_retry_is_refused_while_another_executor_holds_the_lease():
    """A run can be marked needs_attention because its lease was lost, with a holder still alive."""
    rt, calls = Runtime(sqlite3.connect(":memory:")), []
    rid = _interrupted(rt, calls)
    rt.db.execute("INSERT INTO run_leases VALUES (?,?,?,?)", (rid, "other", 0, rt.clock() + 30))
    rt.db.commit()
    with pytest.raises(UserError):
        rt.retry_unknown(rid)
    assert rt.steps(rid)[-1][3] == "started"


def test_retry_without_an_interrupted_write_is_an_error():
    rt = Runtime(sqlite3.connect(":memory:"))
    rid = rt.create("t", "in")
    assert rt.execute(rid, _body([])).status == DONE
    with pytest.raises(UserError):
        rt.retry_unknown(rid)
    with pytest.raises(UserError):
        rt.retry_unknown("nope")


def test_cli_confirm_retry(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("FOREMAN_HOME", str(tmp_path))
    with Store(tmp_path / "foreman.db") as store:
        rid = _interrupted(Runtime(store.db), [])
    assert cli.main(["confirm", rid, "retry"]) == 0
    assert f"foreman resume {rid}" in capsys.readouterr().out
    with Store(tmp_path / "foreman.db") as store:
        assert [s[1] for s in Runtime(store.db).steps(rid)] == ["llm"]
