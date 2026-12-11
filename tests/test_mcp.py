import io
import json
import os
import sqlite3
import subprocess
import sys

import pytest

from foreman import policy as pol
from foreman.events import Tool
from foreman.mcp_server import Server
from foreman.runtime import Runtime


@pytest.fixture
def server():
    conn = sqlite3.connect(":memory:")
    written = []
    tools = [
        Tool("read_x", "Read X.", {"type": "object", "properties": {}}, lambda: "x-data"),
        Tool(
            "write_x",
            "Write X.",
            {"type": "object", "properties": {"v": {"type": "string"}}},
            lambda v: written.append(v) or f"wrote {v}",
            writes=True,
        ),
        Tool("secret", "Never.", {"type": "object"}, lambda: "no"),
        Tool("boom", "Fails.", {"type": "object"}, lambda: 1 / 0),
    ]
    s = Server(tools, Runtime(conn), pol.Policy(tools={"secret": "deny"}))
    s.written = written
    yield s
    conn.close()


def rpc(server, method, params=None, id=1):
    return server.handle({"jsonrpc": "2.0", "id": id, "method": method, "params": params or {}})


def test_initialize_negotiates_version(server):
    r = rpc(server, "initialize", {"protocolVersion": "2025-03-26"})["result"]
    assert r["protocolVersion"] == "2025-03-26" and r["serverInfo"]["name"] == "foreman"
    r = rpc(server, "initialize", {"protocolVersion": "1999-01-01"})["result"]
    assert r["protocolVersion"] == "2025-06-18"


def test_notifications_get_no_reply(server):
    assert server.handle({"jsonrpc": "2.0", "method": "notifications/initialized"}) is None


def test_list_hides_denied_and_annotates(server):
    tools = {t["name"]: t for t in rpc(server, "tools/list")["result"]["tools"]}
    assert "secret" not in tools
    assert tools["read_x"]["annotations"]["readOnlyHint"] is True
    assert tools["write_x"]["annotations"]["destructiveHint"] is True
    assert "requires approval" in tools["write_x"]["description"]


def test_read_call_runs_and_is_journaled(server):
    r = rpc(server, "tools/call", {"name": "read_x", "arguments": {}})["result"]
    assert r == {"content": [{"type": "text", "text": "x-data"}], "isError": False}
    assert server.rt.list()[0].agent == "mcp_tool"


def test_write_call_becomes_pending_approval(server):
    r = rpc(server, "tools/call", {"name": "write_x", "arguments": {"v": "1"}})["result"]
    assert "Pending approval #1" in r["content"][0]["text"] and server.written == []


def test_errors(server):
    assert rpc(server, "tools/call", {"name": "nope"})["error"]["code"] == -32602
    assert rpc(server, "bogus/method")["error"]["code"] == -32601
    r = rpc(server, "tools/call", {"name": "boom", "arguments": {}})["result"]
    assert r["isError"] and "ZeroDivisionError" in r["content"][0]["text"]
    r = rpc(server, "tools/call", {"name": "secret", "arguments": {}})["result"]
    assert r["isError"] and "denied" in r["content"][0]["text"]


def test_transport_handles_bad_json_and_blank_lines(server):
    out = io.StringIO()
    server.serve(io.StringIO('\nnot json\n{"jsonrpc":"2.0","id":7,"method":"ping"}\n'), out)
    lines = [json.loads(x) for x in out.getvalue().splitlines()]
    assert lines[0]["error"]["code"] == -32700 and lines[1] == {
        "jsonrpc": "2.0",
        "id": 7,
        "result": {},
    }


# --- end to end: real `foreman mcp` subprocess, then approve via the real CLI ------


def test_stdio_end_to_end_with_approval(tmp_path):
    home, vault = tmp_path / "home", tmp_path / "vault"
    home.mkdir()
    vault.mkdir()
    (vault / "redis.md").write_text("fix: raise redis timeout to 5s", encoding="utf-8")
    (home / "config.toml").write_text(
        f'github = false\nkb_path = "{vault.as_posix()}"\n', encoding="utf-8"
    )
    env = {
        **os.environ,
        "FOREMAN_HOME": str(home),
        "OPENROUTER_API_KEY": "",
        "PYTHONIOENCODING": "utf-8",
    }
    msgs = [
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "test", "version": "0"},
            },
        },
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {"name": "kb_search", "arguments": {"query": "redis timeout"}},
        },
        {
            "jsonrpc": "2.0",
            "id": 4,
            "method": "tools/call",
            "params": {"name": "kb_save", "arguments": {"path": "new.md", "content": "hello"}},
        },
    ]
    proc = subprocess.run(
        [sys.executable, "-m", "foreman.cli", "mcp"],
        env=env,
        input="\n".join(json.dumps(m) for m in msgs) + "\n",
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
    )
    replies = {r["id"]: r for r in map(json.loads, proc.stdout.splitlines())}
    assert set(replies) == {1, 2, 3, 4}  # stdout is protocol only
    names = {t["name"] for t in replies[2]["result"]["tools"]}
    assert {"kb_search", "kb_save", "foreman_standup", "foreman_approvals"} <= names
    assert "redis.md" in replies[3]["result"]["content"][0]["text"]
    assert "Pending approval #1" in replies[4]["result"]["content"][0]["text"]
    assert not (vault / "new.md").exists()

    approve = subprocess.run(
        [sys.executable, "-m", "foreman.cli", "approve", "1", "--resume"],
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
    )
    assert approve.returncode == 0, approve.stderr
    assert (vault / "new.md").read_text(encoding="utf-8") == "hello"


def test_pending_approvals_scoped_by_owner():
    conn = sqlite3.connect(":memory:")
    rt = Runtime(conn)
    for owner, rid in (("a", "r1"), ("b", "r2")):
        rt.db.execute(
            "INSERT INTO runs2 (id,agent,input,status,output,error,created,updated) "
            "VALUES (?, 'ask','q','WAITING',NULL,NULL,?,?)",
            (rid, rt.clock(), rt.clock()),
        )
        rt.db.execute("INSERT INTO run_owners (run_id, owner) VALUES (?,?)", (rid, owner))
        rt.db.execute(
            "INSERT INTO approvals (run_id,seq,tool,args,status,created) "
            "VALUES (?,1,'write_x','{}','pending',?)",
            (rid, rt.clock()),
        )
    rt.db.commit()
    assert [r[1] for r in rt.pending_approvals("a")] == ["r1"]
    assert [r[1] for r in rt.pending_approvals("b")] == ["r2"]
    assert sorted(r[1] for r in rt.pending_approvals()) == ["r1", "r2"]
    conn.close()


def test_mcp_extra_tool_receives_owner():
    conn = sqlite3.connect(":memory:")
    seen = {}

    def handler(a, owner=None):
        seen["owner"] = owner
        return "ok"

    srv = Server(
        [],
        Runtime(conn),
        pol.Policy(),
        extra={
            "foreman_approvals": (
                {
                    "name": "foreman_approvals",
                    "description": "d",
                    "inputSchema": {"type": "object"},
                },
                handler,
            )
        },
    )
    srv.handle(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "foreman_approvals", "arguments": {}},
        },
        owner="sub-a",
    )
    assert seen["owner"] == "sub-a"
    srv.handle(
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {"name": "foreman_approvals", "arguments": {}},
        },
        owner=None,
    )
    assert seen["owner"] is None
    conn.close()
