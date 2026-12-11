import json

from foreman import policy as pol
from foreman import service, team
from foreman.events import Tool
from foreman.runtime import DONE, WAITING, Runtime
from foreman.store import Store


def call(name, args, id="c1"):
    return {"id": id, "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}


class RoleGateway:
    """Scripted LLM that answers by role: planner, specialist (by tool list), summarizer."""

    def __init__(self, plan, specialist_script):
        self.plan, self.script = plan, specialist_script
        self.seen_tools: list[set[str]] = []
        self.calls = 0

    def complete(self, messages, tools=None, use_cache=True, temperature=0.2, run_id=None):
        self.calls += 1
        system = messages[0]["content"]
        if system.startswith("You plan work"):
            return {"content": json.dumps({"steps": self.plan})}
        if system.startswith("Combine the specialists"):
            return {
                "content": "SUMMARY: "
                + " | ".join(
                    ln for ln in messages[1]["content"].splitlines() if ln.startswith("result")
                )
            }
        self.seen_tools.append({t["function"]["name"] for t in tools or []})
        last = messages[-1]
        if last["role"] == "tool":
            return {"content": "result: " + last["content"].split("\n")[1]}
        role = next(name for name in team.SPECIALISTS if team.SPECIALISTS[name].role in system)
        return self.script[role]


def tools_with(log):
    def mk(n: str, w: bool = False) -> Tool:  # noqa: E731
        return Tool(
            n,
            n,
            {"type": "object"},
            lambda **a: log.append(n) or f"{n}-out",
            writes=w,
        )

    return [
        mk("gh_pr_view"),
        mk("gh_pr_diff"),
        mk("gh_ci_failures"),
        mk("jira_search"),
        mk("jira_create_issue", True),
        mk("memory_search"),
        mk("gh_pr_comment", True),
    ]


# --- plan parsing ------------------------------------------------------------------


def test_parse_plan_validates_merges_and_caps():
    raw = json.dumps(
        {
            "steps": [
                {"agent": "ci_doctor", "task": "diagnose"},
                {"agent": "ci_doctor", "task": "fix"},
                {"agent": "hacker", "task": "rm -rf"},  # unknown: dropped
                {"agent": "ticket_writer", "task": "t1"},
                {"agent": "researcher", "task": "r"},
                {"agent": "pr_reviewer", "task": "p"},
                {"agent": "researcher", "task": "r2"},
            ]
        }
    )
    plan = team.parse_plan("here you go: " + raw)
    assert [s["agent"] for s in plan] == ["ci_doctor", "ticket_writer", "researcher", "pr_reviewer"]
    assert plan[0]["task"] == "diagnose\nThen: fix"
    assert team.parse_plan("not json") == []


# --- orchestration -----------------------------------------------------------------


def test_two_specialists_least_privilege_and_summary():
    log, store = [], Store()
    gw = RoleGateway(
        [{"agent": "ci_doctor", "task": "why red"}, {"agent": "ticket_writer", "task": "file it"}],
        {
            "ci_doctor": {"tool_calls": [call("gh_ci_failures", {})]},
            "ticket_writer": {"tool_calls": [call("jira_search", {})]},
        },
    )
    rt = Runtime(store.db)
    rid = team.run("fix CI and ticket it", tools_with(log), gw, rt, pol.Policy())
    info = rt.get(rid)
    assert info.status == DONE and info.output.startswith("SUMMARY:")
    assert log == ["gh_ci_failures", "jira_search"]
    ci_tools, tw_tools = gw.seen_tools[0], gw.seen_tools[2]
    assert "jira_create_issue" not in ci_tools and "gh_pr_comment" not in ci_tools
    assert "gh_ci_failures" not in tw_tools and "jira_create_issue" in tw_tools
    assert {r.id for r in rt.list()} >= {rid, f"{rid}.0", f"{rid}.1"}
    store.close()


def test_child_approval_suspends_parent_and_resume_from_child_id_runs_write_once():
    log, store = [], Store()
    gw = RoleGateway(
        [{"agent": "ticket_writer", "task": "create the ticket"}],
        {"ticket_writer": {"tool_calls": [call("jira_create_issue", {"summary": "x"})]}},
    )
    tools, rt = tools_with(log), Runtime(store.db)
    rid = team.run("ticket it", tools, gw, rt, pol.Policy())
    assert rt.get(rid).status == WAITING and rt.get(f"{rid}.0").status == WAITING
    ((aid, child_run, tool, _, _),) = rt.pending_approvals()
    assert (child_run, tool, log) == (f"{rid}.0", "jira_create_issue", [])

    rt.decide(aid, approve=True)
    calls_before = gw.calls
    res = service.resume_run(child_run, tools, gw, store, pol.Policy())  # child id -> root
    assert res.run_id == rid and rt.get(rid).status == DONE
    assert log == ["jira_create_issue"]
    assert gw.calls - calls_before == 1  # plan + first child LLM call replayed, not repeated
    store.close()


def test_forced_agent_skips_planner():
    log, store = [], Store()
    gw = RoleGateway([], {"pr_reviewer": {"tool_calls": [call("gh_pr_diff", {})]}})
    rt = Runtime(store.db)
    rid = team.run("review it", tools_with(log), gw, rt, pol.Policy(), forced_agent="pr_reviewer")
    assert rt.get(rid).output == "result: gh_pr_diff-out" and log == ["gh_pr_diff"]
    store.close()


def test_failed_child_is_reported_not_fatal():
    store = Store()

    class Boom(RoleGateway):
        def complete(self, messages, tools=None, use_cache=True, temperature=0.2, run_id=None):
            if not messages[0]["content"].startswith("You plan work"):
                raise RuntimeError("provider down")
            return super().complete(messages, tools, use_cache)

    rt = Runtime(store.db)
    rid = team.run(
        "x", tools_with([]), Boom([{"agent": "researcher", "task": "t"}], {}), rt, pol.Policy()
    )
    assert rt.get(rid).status == DONE and "step failed" in rt.get(rid).output
    store.close()


def test_parse_plan_accepts_meeting_agent():
    raw = json.dumps({"steps": [{"agent": "meeting", "task": "turn transcript into tickets"}]})
    assert [s["agent"] for s in team.parse_plan(raw)] == ["meeting"]
    assert "meeting" in team.planner_prompt()


def test_meeting_specialist_files_tickets_behind_approval():
    log, store = [], Store()
    gw = RoleGateway(
        [],
        {
            "meeting": {
                "tool_calls": [
                    call("jira_create_issue", {"summary": "Add rate limiting by Friday"})
                ]
            }
        },
    )
    tools, rt = tools_with(log), Runtime(store.db)
    rid = team.run(
        "[09:01] Priya: I'll add rate limiting by Friday.",
        tools,
        gw,
        rt,
        pol.Policy(),
        forced_agent="meeting",
    )
    assert rt.get(rid).status == WAITING and rt.get(f"{rid}.0").status == WAITING
    ((aid, child_run, tool, _, _),) = rt.pending_approvals()
    assert (child_run, tool, log) == (f"{rid}.0", "jira_create_issue", [])
    seen = gw.seen_tools[0]  # least privilege: only the meeting allowlist reaches the LLM
    assert seen <= {"jira_search", "jira_create_issue", "memory_search"}
    assert "gh_pr_diff" not in seen and "gh_ci_failures" not in seen

    rt.decide(aid, approve=True)
    res = service.resume_run(child_run, tools, gw, store, pol.Policy())
    assert res.run_id == rid and rt.get(rid).status == DONE
    assert log == ["jira_create_issue"]
    store.close()
