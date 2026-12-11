import json

import pytest

from foreman import service
from foreman.runtime import DONE


class FakeRT:
    def __init__(self, info, executed=None):
        self.info = info
        self.executed = executed or []
        self.db = object()

    def get(self, rid):
        return self.info

    def execute(self, rid, fn):
        self.executed.append((rid, fn))
        return type("I", (), {"id": rid, "status": DONE, "output": "ok", "error": None})()


class Info:
    def __init__(self, agent, input="{}"):
        self.agent = agent
        self.input = input
        self.id = "r1"
        self.status = "waiting"
        self.output = None
        self.error = None


def test_resume_run_mcp_proxy_tool_raises(monkeypatch):
    info = Info("mcp_proxy_tool")
    monkeypatch.setattr(service, "Runtime", lambda db: FakeRT(info))
    with pytest.raises(RuntimeError, match="foreman proxy"):
        service.resume_run("r1", [], object(), type("S", (), {"db": object()})(), object())


def test_resume_run_mcp_tool_agent_executes_tool(monkeypatch):
    info = Info(service.MCP_TOOL_AGENT, input=json.dumps({"tool": "t1", "args": {"x": 1}}))
    rt = FakeRT(info)
    monkeypatch.setattr(service, "Runtime", lambda db: rt)
    called = {}

    def tool_body(tool, args, policy):
        called["tool"] = tool.name
        called["args"] = args

        def body(ctx):
            return "ok"

        return body

    monkeypatch.setattr(service, "tool_body", tool_body)

    class T:
        name = "t1"

    monkeypatch.setattr(
        service.agent, "_result", lambda rt, rid: type("R", (), {"status": DONE, "id": rid})()
    )
    res = service.resume_run("r1", [T()], object(), type("S", (), {"db": object()})(), object())
    assert called == {"tool": "t1", "args": {"x": 1}}
    assert rt.executed and rt.executed[0][0] == "r1"
    assert res.status == DONE


def test_resume_run_mcp_tool_agent_missing_tool(monkeypatch):
    info = Info(service.MCP_TOOL_AGENT, input=json.dumps({"tool": "nope", "args": {}}))
    rt = FakeRT(info)
    monkeypatch.setattr(service, "Runtime", lambda db: rt)
    with pytest.raises(LookupError, match="not available"):
        service.resume_run("r1", [], object(), type("S", (), {"db": object()})(), object())


def test_resume_run_plan_routes_to_team(monkeypatch):
    info = Info("plan")
    rt = FakeRT(info)
    monkeypatch.setattr(service, "Runtime", lambda db: rt)
    seen = {}

    import foreman.team as team

    def fake_resume(root, tools, gateway, runtime, policy, approve):
        seen["root"] = root
        seen["runtime"] = runtime

    monkeypatch.setattr(team, "resume", fake_resume)
    monkeypatch.setattr(service.agent, "_result", lambda rt, rid: {"rid": rid, "ok": True})

    out = service.resume_run(
        "root.1", ["t"], "gw", type("S", (), {"db": object()})(), "pol", "approve"
    )
    assert seen["root"] == ["root", "1"][0] == "root"
    assert out == {"rid": "root", "ok": True}


def test_resume_run_plain_agent(monkeypatch):
    info = Info("ask")
    rt = FakeRT(info)
    monkeypatch.setattr(service, "Runtime", lambda db: rt)
    seen = {}
    monkeypatch.setattr(
        service.agent,
        "resume",
        lambda rid, tools, gateway, store, approve, policy=None: (
            seen.update(
                {
                    "rid": rid,
                    "tools": tools,
                    "gateway": gateway,
                    "store": store,
                    "approve": approve,
                    "policy": policy,
                }
            )
            or "RESUMED"
        ),
    )
    out = service.resume_run(
        "r1", ["t"], "gw", type("S", (), {"db": object()})(), "pol", approve="a"
    )
    assert out == "RESUMED"
    assert seen["rid"] == "r1"
    assert seen["policy"] == "pol"
