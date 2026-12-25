"""A run can wait for days, so policy.toml and the live connectors may change before it
resumes. Replay must follow what the journal recorded, not what would be decided now."""

import json

import pytest

from foreman import agent
from foreman import policy as pol
from foreman.events import Tool
from foreman.mcp_proxy import ProxyServer
from foreman.mcp_server import tool_body
from foreman.runtime import ATTENTION, DONE, FAILED, WAITING, Mismatch, Runtime
from foreman.store import Store


def call(i, name, **args):
    fn = {"name": name, "arguments": json.dumps(args)}
    return {"id": f"c{i}", "type": "function", "function": fn}


def turn(*calls):
    return {"content": "", "tool_calls": list(calls)}


FINAL = {"content": "done"}
COMMENT_THEN_TICKET = [turn(call(1, "comment", body="hi")), turn(call(2, "ticket", s="x")), FINAL]


class Script:
    """A model that always gives the same reply at the same point of the conversation."""

    def __init__(self, *turns):
        self.turns = turns

    def complete(self, messages, **_):
        return self.turns[sum(m["role"] == "assistant" for m in messages)]


class World:
    def __init__(self):
        self.store = Store()
        self.rt = Runtime(self.store.db)
        self.log = []

        def write(name):
            return Tool(name, "", {}, lambda **k: self.log.append(name) or f"{name} ok", True)

        # `log` lists the writes that really ran
        self.tools = [write("comment"), write("ticket"), write("note")]
        self.tools.append(Tool("read", "", {}, lambda: "read ok"))

    def without(self, name):
        return [t for t in self.tools if t.name != name]

    def pending(self):
        return [(a[0], a[2]) for a in self.rt.pending_approvals()]

    def approve(self):
        ((aid, _),) = self.pending()
        self.rt.decide(aid, True)


@pytest.fixture
def w():
    world = World()
    yield world
    world.store.close()


def rules(**tools):
    return pol.Policy(tools=tools)


def waiting_on_second_write(w, llm, policy=None):
    """The comment is approved and posted; the run now waits for the ticket."""
    rid = agent.run("q", w.tools, llm, w.store, policy=policy).run_id
    w.approve()
    assert agent.resume(rid, w.tools, llm, w.store, policy=policy).status == WAITING
    assert w.log == ["comment"]
    return rid


@pytest.mark.parametrize("now", ["allow", "deny"])
def test_finished_write_is_not_repeated_when_its_policy_changes(w, now):
    llm = Script(*COMMENT_THEN_TICKET)
    rid = waiting_on_second_write(w, llm)
    w.approve()
    res = agent.resume(rid, w.tools, llm, w.store, policy=rules(comment=now))
    assert (res.status, res.answer) == (DONE, "done")
    assert w.log == ["comment", "ticket"]


def test_finished_allowed_write_is_not_asked_about_later(w):
    llm = Script(*COMMENT_THEN_TICKET)
    rid = agent.run("q", w.tools, llm, w.store, policy=rules(comment="allow")).run_id
    assert w.pending() == [(1, "ticket")]
    w.approve()
    res = agent.resume(rid, w.tools, llm, w.store, policy=rules(comment="ask"))
    assert res.status == DONE and w.log == ["comment", "ticket"] and w.pending() == []


def test_approval_answered_in_the_terminal_is_not_asked_again_detached(w):
    llm = Script(*COMMENT_THEN_TICKET)

    def answer(tool, args):
        if tool.name == "ticket":
            raise RuntimeError("terminal closed")
        return True

    rid = agent.run("q", w.tools, llm, w.store, answer).run_id
    assert w.log == ["comment"]
    assert agent.resume(rid, w.tools, llm, w.store).status == WAITING
    assert w.pending() == [(1, "ticket")]
    w.approve()
    assert agent.resume(rid, w.tools, llm, w.store).status == DONE
    assert w.log == ["comment", "ticket"]


def test_deny_still_stops_an_approved_write_that_has_not_run(w):
    llm = Script(turn(call(1, "comment", body="hi")), FINAL)
    rid = agent.run("q", w.tools, llm, w.store).run_id
    w.approve()
    res = agent.resume(rid, w.tools, llm, w.store, policy=rules(comment="deny"))
    assert res.status == DONE and w.log == []
    assert res.trace[-1]["output"] == "denied by policy"


def test_deny_settles_a_pending_approval(w):
    llm = Script(turn(call(1, "comment", body="hi")), FINAL)
    rid = agent.run("q", w.tools, llm, w.store).run_id
    res = agent.resume(rid, w.tools, llm, w.store, policy=rules(comment="deny"))
    assert res.status == DONE and w.log == [] and w.pending() == []


def test_pending_approval_still_needs_an_answer_after_allow(w):
    llm = Script(turn(call(1, "comment", body="hi")), FINAL)
    rid = agent.run("q", w.tools, llm, w.store).run_id
    allow = rules(comment="allow")
    assert agent.resume(rid, w.tools, llm, w.store, policy=allow).status == WAITING
    assert w.log == []
    w.approve()
    assert agent.resume(rid, w.tools, llm, w.store, policy=allow).status == DONE
    assert w.log == ["comment"]


def test_finished_calls_replay_when_their_tool_is_gone(w):
    llm = Script(turn(call(1, "read"), call(2, "comment", body="hi")), *COMMENT_THEN_TICKET[1:])
    rid = waiting_on_second_write(w, llm)
    w.approve()
    ticket_only = [t for t in w.tools if t.name == "ticket"]
    res = agent.resume(rid, ticket_only, llm, w.store)
    assert res.status == DONE and w.log == ["comment", "ticket"]


def test_missing_tool_does_not_make_a_later_write_run_again(w):
    """Skipping the missing tool moved the next write onto a step number that looked unused."""
    both = turn(call(1, "comment", body="hi"), call(2, "ticket", s="x"))
    llm = Script(both, turn(call(3, "note")), FINAL)
    policy = rules(ticket="allow")
    rid = agent.run("q", w.tools, llm, w.store, policy=policy).run_id
    w.approve()
    assert agent.resume(rid, w.tools, llm, w.store, policy=policy).status == WAITING
    w.approve()
    res = agent.resume(rid, w.without("comment"), llm, w.store, policy=policy)
    assert res.status == DONE and w.log == ["comment", "ticket", "note"]


def test_approved_write_waits_for_its_tool_to_come_back(w):
    llm = Script(turn(call(1, "comment", body="hi")), FINAL)
    rid = agent.run("q", w.tools, llm, w.store).run_id
    w.approve()
    res = agent.resume(rid, w.without("comment"), llm, w.store)
    assert res.status == FAILED and "comment is not available" in res.answer
    assert agent.resume(rid, w.tools, llm, w.store).status == DONE
    assert w.log == ["comment"]


def test_unknown_tool_stays_unknown_when_it_appears_later(w):
    llm = Script(turn(call(1, "read")), *COMMENT_THEN_TICKET[1:])
    rid = agent.run("q", w.without("read"), llm, w.store).run_id
    w.approve()
    assert agent.resume(rid, w.tools, llm, w.store).status == DONE
    assert w.log == ["ticket"]


def test_runs_saved_before_unknown_tools_were_journaled_still_resume(w):
    llm = Script(turn(call(1, "nope")), COMMENT_THEN_TICKET[1], FINAL)
    rid = agent.run("q", w.tools, llm, w.store).run_id
    # what 0.3.1 wrote: no step for the unknown tool, everything after it one lower
    w.store.db.execute("DELETE FROM steps WHERE run_id=? AND seq=1", (rid,))
    w.store.db.execute("UPDATE steps SET seq=seq-1 WHERE run_id=? AND seq>1", (rid,))
    w.store.db.execute("UPDATE approvals SET seq=seq-1 WHERE run_id=?", (rid,))
    w.store.db.commit()
    w.approve()
    assert agent.resume(rid, w.tools, llm, w.store).status == DONE
    assert w.log == ["ticket"]


def _crash_mid_write(w, rid, body):
    """Approve, then leave the write 'started' as a killed process would."""
    assert w.rt.execute(rid, body(pol.Policy())).status == WAITING
    w.approve()

    class Killed(BaseException):
        pass

    with pytest.raises(Killed):
        w.rt.execute(rid, body(pol.Policy(), Killed))


@pytest.mark.parametrize("kind", ["server", "proxy"])
def test_mcp_write_cut_off_by_a_crash_is_not_rerun_after_allow(w, kind):
    ran = []

    def body(policy, boom=None):
        def fn(**_):
            ran.append("w")
            if boom:
                raise boom
            return {"content": []}

        if kind == "server":
            return tool_body(Tool("w", "", {}, fn, writes=True), {}, policy)
        proxy = ProxyServer(None, w.rt, policy)
        proxy._forward_call = lambda name, args: fn()
        return proxy._make_body("w", {}, writes=True)

    rid = w.rt.create("mcp_tool", "{}")
    _crash_mid_write(w, rid, body)
    assert w.rt.execute(rid, body(rules(w="allow"))).status == ATTENTION
    assert ran == ["w"]


def test_step_refuses_to_fill_a_gap_in_the_journal(w):
    rid = w.rt.create("x", "")

    def first(ctx):
        ctx.approval("comment", {})
        ctx.step("tool", "comment", {}, lambda: w.log.append("comment"), side_effect=True)
        raise RuntimeError("stop")

    w.rt.execute(rid, first)
    w.approve()
    w.rt.execute(rid, first)

    def diverged(ctx):
        return ctx.step("tool", "comment", {}, lambda: w.log.append("comment"), side_effect=True)

    info = w.rt.execute(rid, diverged)
    assert info.status == FAILED and Mismatch.__name__ in info.error
    assert w.log == ["comment"]
