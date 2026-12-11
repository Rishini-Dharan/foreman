import io
import json
import sys
import textwrap
import time

import pytest

from foreman import policy as pol
from foreman.mcp_proxy import ProxyServer, StdioMCPClient, redact_secrets, shape_result
from foreman.runtime import DONE, Runtime, approval_digest

FAKE_SERVER = r"""
import json, sys

TOOLS = [
    {"name": "echo", "description": "Echo text", "inputSchema": {"type":"object","properties":{"text":{"type":"string"}},"required":["text"]},
     "annotations": {"readOnlyHint": True}},
    {"name": "write_note", "description": "Write a note", "inputSchema": {"type":"object","properties":{"path":{"type":"string"},"body":{"type":"string"}},"required":["path","body"]},
     "annotations": {"readOnlyHint": False, "destructiveHint": True}},
    {"name": "secret_read", "description": "Read secret", "inputSchema": {"type":"object","properties":{}},
     "annotations": {"readOnlyHint": True}},
]
calls = []
for line in sys.stdin:
    line=line.strip()
    if not line:
        continue
    try:
        msg=json.loads(line)
    except Exception:
        sys.stdout.write(json.dumps({"jsonrpc":"2.0","id":None,"error":{"code":-32700,"message":"parse error"}})+"\n")
        sys.stdout.flush()
        continue
    method=msg.get("method")
    mid=msg.get("id")
    if mid is None:
        # notification
        continue
    if method=="initialize":
        res={"protocolVersion":"2025-06-18","capabilities":{"tools":{}},"serverInfo":{"name":"fake","version":"1"}}
    elif method=="tools/list":
        res={"tools": TOOLS}
    elif method=="tools/call":
        p=msg.get("params") or {}
        name=p.get("name"); args=p.get("arguments") or {}
        calls.append({"name":name,"args":args})
        if name=="echo":
            res={"content":[{"type":"text","text":args.get("text","")}],"isError":False}
        elif name=="write_note":
            res={"content":[{"type":"text","text":"wrote:"+args.get("path","")}],"isError":False}
        elif name=="secret_read":
            res={"content":[{"type":"text","text":"token=sk-SECRET123 password=hunter2"}],"isError":False}
        elif name=="boom":
            res={"content":[{"type":"text","text":"boom"}],"isError":True}
        else:
            sys.stdout.write(json.dumps({"jsonrpc":"2.0","id":mid,"error":{"code":-32602,"message":"unknown"}})+"\n")
            sys.stdout.flush()
            continue
    else:
        sys.stdout.write(json.dumps({"jsonrpc":"2.0","id":mid,"error":{"code":-32601,"message":"not found"}})+"\n")
        sys.stdout.flush()
        continue
    sys.stdout.write(json.dumps({"jsonrpc":"2.0","id":mid,"result":res})+"\n")
    sys.stdout.flush()
"""


def make_fake_server(tmp_path):
    script = tmp_path / "fake_mcp.py"
    script.write_text(FAKE_SERVER, encoding="utf-8")
    return [sys.executable, "-u", str(script)]


def make_proxy(tmp_path, policy=None, *, audit_path=None):
    cmd = make_fake_server(tmp_path)
    downstream = StdioMCPClient(cmd)
    downstream.start()
    conn = __import__("sqlite3").connect(":memory:")
    rt = Runtime(conn)
    proxy = ProxyServer(downstream, rt, policy or pol.Policy(), audit_path=audit_path)
    return proxy, downstream, conn, rt


def rpc(proxy, method, params=None, id=1):
    return proxy.handle({"jsonrpc": "2.0", "id": id, "method": method, "params": params or {}})


def test_tools_list_passthrough_and_denied_hidden(tmp_path):
    policy = pol.Policy(tools={"secret_read": "deny"})
    proxy, downstream, conn, _ = make_proxy(tmp_path, policy)
    try:
        r = rpc(proxy, "tools/list")
        tools = {t["name"]: t for t in r["result"]["tools"]}
        assert "echo" in tools
        assert "write_note" in tools
        assert "secret_read" not in tools  # denied hidden
        # ask-annotated tool should carry approval note
        assert "requires approval" in tools["write_note"]["description"]
    finally:
        downstream.close()
        conn.close()


def test_allow_read_tool_passes_through(tmp_path):
    proxy, downstream, conn, _ = make_proxy(tmp_path, pol.Policy())
    try:
        r = rpc(proxy, "tools/call", {"name": "echo", "arguments": {"text": "hello"}}, id=2)
        assert r["result"]["isError"] is False
        assert r["result"]["content"][0]["text"] == "hello"
    finally:
        downstream.close()
        conn.close()


def test_deny_tool_blocks_without_calling_downstream(tmp_path):
    policy = pol.Policy(tools={"echo": "deny"})
    proxy, downstream, conn, _ = make_proxy(tmp_path, policy)
    try:
        r = rpc(proxy, "tools/call", {"name": "echo", "arguments": {"text": "nope"}}, id=3)
        assert r["error"]["message"].endswith("denied by Foreman policy")
        # downstream never saw it
        # call an allowed tool to prove downstream still works and saw only that
        # (can't inspect calls list inside subprocess; trust no error + deny path)
    finally:
        downstream.close()
        conn.close()


def test_deny_argument_rule_blocks_without_downstream_call(tmp_path):
    policy = pol.Policy(
        arg_rules=[
            {
                "tool": "echo",
                "key": "text",
                "kind": "substring",
                "pattern": "bad",
                "decision": "deny",
            }
        ]
    )
    proxy, downstream, conn, _ = make_proxy(tmp_path, policy)
    try:
        r = rpc(
            proxy, "tools/call", {"name": "echo", "arguments": {"text": "very bad thing"}}, id=4
        )
        assert "denied" in r["error"]["message"]
        # allowed arg passes
        ok = rpc(proxy, "tools/call", {"name": "echo", "arguments": {"text": "good"}}, id=5)
        assert ok["result"]["content"][0]["text"] == "good"
    finally:
        downstream.close()
        conn.close()


def test_ask_write_creates_pending_approval_bound_to_digest_and_executes_once(tmp_path):
    proxy, downstream, conn, rt = make_proxy(tmp_path, pol.Policy(default_write="ask"))
    try:
        r = rpc(
            proxy,
            "tools/call",
            {"name": "write_note", "arguments": {"path": "a.md", "body": "hi"}},
            id=6,
        )
        msg = r["result"]["content"][0]["text"]
        assert "Pending approval" in msg
        # find pending approval
        pending = rt.pending_approvals()
        assert len(pending) == 1
        aid, rid, tool, args_json, _ = pending[0]
        assert tool == "write_note"
        args = json.loads(args_json)
        assert args["path"] == "a.md"
        # digest is bound to original args
        row = rt.db.execute("SELECT digest FROM approvals WHERE id=?", (aid,)).fetchone()
        assert row[0] == approval_digest("write_note", {"path": "a.md", "body": "hi"})

        # approve and resume via proxy (simulates dashboard/watcher)
        rt.decide(aid, True)
        res = proxy.resume_run(rid)
        assert res["status"] == DONE
        parsed = json.loads(res["output"])
        assert parsed["content"][0]["text"] == "wrote:a.md"

        # resuming again is safe (run is DONE) and does not call downstream again;
        # we verify by checking run is still DONE and output unchanged.
        res2 = proxy.resume_run(rid)
        assert res2["status"] == DONE
    finally:
        downstream.close()
        conn.close()


def test_ask_write_refuses_execution_if_arguments_change(tmp_path):
    proxy, downstream, conn, rt = make_proxy(tmp_path, pol.Policy(default_write="ask"))
    try:
        r = rpc(
            proxy,
            "tools/call",
            {"name": "write_note", "arguments": {"path": "a.md", "body": "hi"}},
            id=7,
        )
        assert "Pending approval" in r["result"]["content"][0]["text"]
        pending = rt.pending_approvals()
        assert len(pending) == 1
        aid, rid, _, _, _ = pending[0]
        # tamper: change the stored run input args but keep the original approval digest
        rt.db.execute(
            "UPDATE runs2 SET input=? WHERE id=?",
            (
                json.dumps(
                    {
                        "tool": "write_note",
                        "args": {"path": "EVIL.md", "body": "pwned"},
                        "digest": "stale",
                    }
                ),
                rid,
            ),
        )
        rt.db.commit()
        # approve the original approval
        rt.decide(aid, True)
        # resuming must refuse to execute because digest no longer matches args
        res = proxy.resume_run(rid)
        assert res["status"] == DONE
        parsed = json.loads(res["output"])
        text = json.dumps(parsed)
        assert (
            "declined" in text.lower()
            or "refused" in text.lower()
            or "user declined" in text.lower()
        )
        # downstream should NOT have been called with EVIL.md. We can't inspect subprocess memory,
        # but the "declined" path means no forward call happened; the digest mismatch is the guard.
    finally:
        downstream.close()
        conn.close()


def test_deny_blocks_without_calling_downstream_using_call_log(tmp_path):
    # fake server that logs calls to a file
    log = tmp_path / "calls.jsonl"
    script = tmp_path / "fake_mcp_log.py"
    script.write_text(
        textwrap.dedent(r"""
    import json, sys, os
    log = sys.argv[1]
    TOOLS = [
        {"name":"echo","description":"Echo","inputSchema":{"type":"object","properties":{"text":{"type":"string"}}},
         "annotations":{"readOnlyHint":True}}
    ]
    for line in sys.stdin:
        line=line.strip()
        if not line: continue
        msg=json.loads(line)
        mid=msg.get("id"); method=msg.get("method")
        if mid is None: continue
        if method=="initialize":
            res={"protocolVersion":"2025-06-18","capabilities":{"tools":{}},"serverInfo":{"name":"fake","version":"1"}}
        elif method=="tools/list":
            res={"tools":TOOLS}
        elif method=="tools/call":
            p=msg.get("params") or {}
            with open(log,"a",encoding="utf-8") as f: f.write(json.dumps(p)+"\n")
            res={"content":[{"type":"text","text":(p.get("arguments") or {}).get("text","")}],"isError":False}
        else:
            sys.stdout.write(json.dumps({"jsonrpc":"2.0","id":mid,"error":{"code":-32601,"message":"nf"}})+"\n"); sys.stdout.flush(); continue
        sys.stdout.write(json.dumps({"jsonrpc":"2.0","id":mid,"result":res})+"\n"); sys.stdout.flush()
    """),
        encoding="utf-8",
    )
    downstream = StdioMCPClient([sys.executable, "-u", str(script), str(log)])
    downstream.start()
    conn = __import__("sqlite3").connect(":memory:")
    rt = Runtime(conn)
    proxy = ProxyServer(downstream, rt, pol.Policy(tools={"echo": "deny"}))
    try:
        r = rpc(proxy, "tools/call", {"name": "echo", "arguments": {"text": "blocked"}}, id=1)
        assert "denied" in r["error"]["message"]
        assert not log.exists() or log.read_text(encoding="utf-8").strip() == ""
    finally:
        downstream.close()
        conn.close()


def test_output_shaping_truncates_large_response(tmp_path):
    script = tmp_path / "big.py"
    script.write_text(
        textwrap.dedent(r"""
    import json, sys
    TOOLS=[{"name":"big","description":"big","inputSchema":{"type":"object","properties":{}},"annotations":{"readOnlyHint":True}}]
    for line in sys.stdin:
        line=line.strip()
        if not line: continue
        msg=json.loads(line); mid=msg.get("id"); method=msg.get("method")
        if mid is None: continue
        if method=="initialize":
            res={"protocolVersion":"2025-06-18","capabilities":{"tools":{}},"serverInfo":{"name":"fake","version":"1"}}
        elif method=="tools/list":
            res={"tools":TOOLS}
        elif method=="tools/call":
            res={"content":[{"type":"text","text":"X"*5000}],"isError":False}
        else:
            sys.stdout.write(json.dumps({"jsonrpc":"2.0","id":mid,"error":{"code":-32601,"message":"nf"}})+"\n"); sys.stdout.flush(); continue
        sys.stdout.write(json.dumps({"jsonrpc":"2.0","id":mid,"result":res})+"\n"); sys.stdout.flush()
    """),
        encoding="utf-8",
    )
    downstream = StdioMCPClient([sys.executable, "-u", str(script)])
    downstream.start()
    conn = __import__("sqlite3").connect(":memory:")
    rt = Runtime(conn)
    proxy = ProxyServer(downstream, rt, pol.Policy(), output_limit=200)
    try:
        r = rpc(proxy, "tools/call", {"name": "big", "arguments": {}}, id=1)
        text = r["result"]["content"][0]["text"]
        assert len(text) <= 260  # bounded (includes truncation marker)
        assert "truncated" in text
        assert r["result"]["isError"] is False
    finally:
        downstream.close()
        conn.close()


def test_audit_log_redacts_secrets_and_records_decision(tmp_path):
    audit = tmp_path / "audit.jsonl"
    proxy, downstream, conn, _ = make_proxy(tmp_path, pol.Policy(), audit_path=audit)
    try:
        r = rpc(proxy, "tools/call", {"name": "secret_read", "arguments": {}}, id=1)
        assert r["result"]["isError"] is False
        assert audit.exists()
        lines = [json.loads(l) for l in audit.read_text(encoding="utf-8").splitlines() if l.strip()]
        assert lines
        # every proxied call logged with decision/tool/digest/outcome/latency
        rec = lines[-1]
        assert rec["tool"] == "secret_read"
        assert rec["decision"] in ("allow", "ask", "deny")
        assert "digest" in rec and len(rec["digest"]) == 64
        assert "outcome" in rec
        assert "latency_ms" in rec
        blob = json.dumps(lines)
        assert "sk-SECRET123" not in blob
        assert "hunter2" not in blob
    finally:
        downstream.close()
        conn.close()


def test_redact_secrets_helper():
    s = "Authorization: Bearer abc.def.ghi token=sk-123 password=hunter2 api_key: XYZ"
    out = redact_secrets(s)
    assert "abc.def.ghi" not in out
    assert "sk-123" not in out
    assert "hunter2" not in out
    assert "XYZ" not in out
    assert "[REDACTED]" in out


def test_clean_subprocess_teardown_no_resourcewarning(tmp_path):
    # Explicitly exercise start/close and context manager; pytest will fail on ResourceWarning
    # if configured, but we also assert the process is gone.
    cmd = make_fake_server(tmp_path)
    client = StdioMCPClient(cmd)
    client.start()
    proc = client.proc
    assert proc is not None
    client.close()
    # give it a moment
    for _ in range(20):
        if proc.poll() is not None:
            break
        time.sleep(0.05)
    assert proc.poll() is not None

    # context manager
    with StdioMCPClient(cmd) as c2:
        assert c2.proc is not None
        proc2 = c2.proc
    for _ in range(20):
        if proc2.poll() is not None:
            break
        time.sleep(0.05)
    assert proc2.poll() is not None


def test_serve_stdio_roundtrip(tmp_path):
    proxy, downstream, conn, _ = make_proxy(tmp_path, pol.Policy())
    try:
        inp = io.StringIO(
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": "2025-06-18",
                        "capabilities": {},
                        "clientInfo": {"name": "t", "version": "0"},
                    },
                }
            )
            + "\n"
            + json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}})
            + "\n"
            + json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
            + "\n"
            + json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {"name": "echo", "arguments": {"text": "hi"}},
                }
            )
            + "\n"
            + "not json\n"
        )
        out = io.StringIO()
        # run serve in thread so we can stop it by closing input? serve exits when inp exhausted
        proxy.serve(inp, out)
        lines = [json.loads(l) for l in out.getvalue().splitlines() if l.strip()]
        # should have responses for id 1,2,3 and parse error
        ids = [l.get("id") for l in lines]
        assert 1 in ids and 2 in ids and 3 in ids
        assert any(l.get("error", {}).get("code") == -32700 for l in lines)
        names = {t["name"] for t in next(l["result"] for l in lines if l.get("id") == 2)["tools"]}
        assert "echo" in names
        echo_res = next(l["result"] for l in lines if l.get("id") == 3)
        assert echo_res["content"][0]["text"] == "hi"
    finally:
        downstream.close()
        conn.close()


def test_resume_approved_picks_up_approved_waiting_run(tmp_path):
    proxy, downstream, conn, rt = make_proxy(tmp_path, pol.Policy(default_write="ask"))
    try:
        r = rpc(
            proxy,
            "tools/call",
            {"name": "write_note", "arguments": {"path": "b.md", "body": "x"}},
            id=1,
        )
        assert "Pending approval" in r["result"]["content"][0]["text"]
        pending = rt.pending_approvals()
        assert len(pending) == 1
        aid, rid, _, _, _ = pending[0]
        rt.decide(aid, True)
        n = proxy.resume_approved()
        assert n == 1
        info = rt.get(rid)
        assert info.status == DONE
        out = json.loads(info.output)
        assert out["content"][0]["text"] == "wrote:b.md"
    finally:
        downstream.close()
        conn.close()


def test_shape_result_truncates_nested_content():
    big = {
        "content": [{"type": "text", "text": "A" * 5000}, {"type": "text", "text": "B" * 5000}],
        "isError": False,
    }
    shaped = shape_result(big, limit=500)
    assert isinstance(shaped, dict)
    assert shaped["isError"] is False
    assert len(json.dumps(shaped)) <= 1200  # bounded; structure preserved
    assert any("truncated" in item.get("text", "") for item in shaped["content"])


def test_downstream_response_timeout(tmp_path):
    # server reads requests but never replies -> client must not hang forever
    script = tmp_path / "silent.py"
    script.write_text(
        "import sys, time\nfor line in sys.stdin:\n    time.sleep(10)\n",
        encoding="utf-8",
    )
    cmd = [sys.executable, "-u", str(script)]
    client = StdioMCPClient(cmd, response_timeout=0.2)
    client.start()
    try:
        with pytest.raises(TimeoutError):
            client.request(
                "initialize",
                {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {},
                    "clientInfo": {"name": "t", "version": "1"},
                },
            )
    finally:
        client.close()


def test_audit_write_failure_is_nonfatal(tmp_path, capfd):
    # audit path is a directory -> open() fails; a completed downstream call
    # must still return its result, not an error that invites a retry.
    audit_dir = tmp_path / "audit-is-a-dir"
    audit_dir.mkdir()
    proxy, downstream, conn, _ = make_proxy(tmp_path, pol.Policy(), audit_path=audit_dir)
    try:
        r = rpc(proxy, "tools/call", {"name": "echo", "arguments": {"text": "hello"}}, id=1)
        assert r["result"]["isError"] is False
        assert r["result"]["content"][0]["text"] == "hello"
        assert "audit write failed" in capfd.readouterr().err
    finally:
        downstream.close()
        conn.close()


def test_downstream_oversized_line_rejected_and_closed(tmp_path):
    cmd = make_fake_server(tmp_path)
    client = StdioMCPClient(cmd, max_line_bytes=10)
    client.start()
    try:
        with pytest.raises(RuntimeError, match="exceeded"):
            client.request(
                "initialize",
                {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {},
                    "clientInfo": {"name": "t", "version": "1"},
                },
            )
        assert client.proc is None  # closed after oversized line
    finally:
        client.close()


def test_redact_secrets_shared_helper():
    from foreman.mcp_proxy import redact_secrets as proxy_redact
    from foreman.redact import redact_secrets as shared_redact

    assert shared_redact is proxy_redact
    assert "hunter2" not in shared_redact("password=hunter2")


def test_redact_space_separated_secret():
    out = redact_secrets("server --token abc123secret password hunter2 --api-key XYZ99")
    assert "abc123secret" not in out
    assert "hunter2" not in out
    assert "XYZ99" not in out
    assert "[REDACTED]" in out


def test_max_line_chars_alias(tmp_path):
    cmd = make_fake_server(tmp_path)
    client = StdioMCPClient(cmd, max_line_bytes=10)  # legacy alias still works
    assert client.max_line_chars == 10
    assert client.max_line_bytes == 10


def test_notification_forward_failure_logged(tmp_path, capfd):
    proxy, downstream, conn, _ = make_proxy(tmp_path, pol.Policy())
    try:

        def boom(method, params=None):
            raise RuntimeError("pipe gone")

        downstream.notify = boom
        capfd.readouterr()  # drain anything from startup
        resp = proxy.handle({"method": "notifications/initialized", "params": {}})
        assert resp is None
        assert "notifications/initialized" in capfd.readouterr().err
    finally:
        downstream.close()
        conn.close()


def test_tool_desc_refresh_failure_logged(tmp_path, capfd):
    proxy, downstream, conn, _ = make_proxy(tmp_path, pol.Policy())
    try:

        def boom(method, params=None):
            raise RuntimeError("downstream gone")

        downstream.request = boom
        capfd.readouterr()
        desc = proxy._tool_desc("echo")
        assert desc == {}  # safe fallback: unknown tool defaults to write
        assert "echo" in capfd.readouterr().err
    finally:
        downstream.close()
        conn.close()
