import http.client
import json
import os
import socket
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import pytest

from foreman import policy as pol
from foreman.events import Tool
from foreman.mcp_server import Server, serve_http
from foreman.runtime import Runtime

REPO = Path(__file__).resolve().parent.parent
ACCEPT = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}


def make_httpd(token=None):
    conn = sqlite3.connect(":memory:", check_same_thread=False)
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
    ]
    srv = Server(tools, Runtime(conn), pol.Policy())
    httpd = serve_http(srv, "127.0.0.1", 0, token)
    return httpd, written, conn


@pytest.fixture
def http_env():
    httpd, written, conn = make_httpd()
    yield {"port": httpd.server_address[1], "written": written}
    httpd.shutdown()
    httpd.server_close()
    conn.close()


def req(port, method, path, body=None, headers=None, raw=None):
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    try:
        payload = raw if raw is not None else (json.dumps(body) if body is not None else None)
        c.request(method, path, body=payload, headers=headers or {})
        r = c.getresponse()
        data = r.read()
        hdrs = {k.lower(): v for k, v in r.getheaders()}
        status = r.status
    finally:
        c.close()
    try:
        parsed = json.loads(data) if data else None
    except json.JSONDecodeError:
        parsed = None
    return status, hdrs, parsed, data


def rpc(port, method, params=None, id=1, session=None, extra_headers=None):
    h = dict(ACCEPT)
    if session:
        h["Mcp-Session-Id"] = session
    h.update(extra_headers or {})
    body = {"jsonrpc": "2.0", "id": id, "method": method, "params": params or {}}
    return req(port, "POST", "/mcp", body=body, headers=h)


def test_initialize_issues_session_and_tools_flow(http_env):
    code, h, r, _ = rpc(
        http_env["port"],
        "initialize",
        {
            "protocolVersion": "2025-06-18",
            "capabilities": {},
            "clientInfo": {"name": "t", "version": "0"},
        },
    )
    assert code == 200 and r["result"]["protocolVersion"] == "2025-06-18"
    sid = h.get("mcp-session-id")
    assert sid, "initialize must issue an Mcp-Session-Id"
    code, _, r, _ = rpc(http_env["port"], "tools/list", session=sid)
    assert code == 200 and {t["name"] for t in r["result"]["tools"]} == {"read_x", "write_x"}
    code, _, r, _ = rpc(
        http_env["port"], "tools/call", {"name": "read_x", "arguments": {}}, session=sid
    )
    assert r["result"]["content"][0]["text"] == "x-data"
    code, _, r, _ = rpc(
        http_env["port"], "tools/call", {"name": "write_x", "arguments": {"v": "1"}}, session=sid
    )
    assert "Pending approval #1" in r["result"]["content"][0]["text"]  # approval flow intact
    assert http_env["written"] == []


def test_notification_gets_202_and_unknown_session_404(http_env):
    code, _, _, data = req(
        http_env["port"],
        "POST",
        "/mcp",
        body={"jsonrpc": "2.0", "method": "notifications/initialized"},
        headers=ACCEPT,
    )
    assert code == 202 and data == b""
    code, _, r, _ = rpc(http_env["port"], "ping", session="bogus-session")
    assert code == 404 and r["error"]["code"] == -32001


def test_delete_terminates_session(http_env):
    _, h, _, _ = rpc(http_env["port"], "initialize", {"protocolVersion": "2025-06-18"})
    sid = h["mcp-session-id"]
    code, _, _, _ = req(http_env["port"], "DELETE", "/mcp", headers={"Mcp-Session-Id": sid})
    assert code == 204
    code, _, _, _ = rpc(http_env["port"], "ping", session=sid)
    assert code == 404


def test_bad_json_and_batch(http_env):
    code, _, r, _ = req(http_env["port"], "POST", "/mcp", raw="not json", headers=ACCEPT)
    assert code == 400 and r["error"]["code"] == -32700
    batch = [
        {"jsonrpc": "2.0", "id": 1, "method": "ping"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
    ]
    code, _, r, _ = req(http_env["port"], "POST", "/mcp", body=batch, headers=ACCEPT)
    assert code == 200 and isinstance(r, list) and r[0]["result"] == {}
    assert r[1]["result"]["tools"]


def test_foreign_origin_and_host_rejected(http_env):
    code, _, _, _ = rpc(http_env["port"], "ping", extra_headers={"Origin": "https://evil.example"})
    assert code == 403
    c = http.client.HTTPConnection("127.0.0.1", http_env["port"], timeout=10)
    try:
        c.request(
            "POST",
            "/mcp",
            body=json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping"}),
            headers={**ACCEPT, "Host": "evil.example:9999"},
        )
        assert c.getresponse().status == 403
    finally:
        c.close()


def test_token_required_when_configured():
    httpd, _, conn = make_httpd(token="s3cret")
    port = httpd.server_address[1]
    try:
        code, _, _, _ = rpc(port, "ping")
        assert code == 403
        code, _, r, _ = rpc(port, "ping", extra_headers={"Authorization": "Bearer s3cret"})
        assert code == 200 and r["result"] == {}
        code, _, _, _ = rpc(port, "ping", extra_headers={"Authorization": "Bearer wrong"})
        assert code == 403
        # a non-ASCII token must be a clean 403, not a dropped connection
        code, _, _, _ = rpc(port, "ping", extra_headers={"Authorization": "Bearer ünïcode"})
        assert code == 403
    finally:
        httpd.shutdown()
        httpd.server_close()
        conn.close()


def test_sse_stream_opens(http_env):
    s = socket.create_connection(("127.0.0.1", http_env["port"]), timeout=5)
    try:
        host = f"127.0.0.1:{http_env['port']}".encode()
        s.sendall(b"GET /mcp HTTP/1.1\r\nHost: " + host + b"\r\nAccept: text/event-stream\r\n\r\n")
        buf = b""
        while b": connected" not in buf:
            chunk = s.recv(4096)
            assert chunk, "stream closed before greeting"
            buf += chunk
        assert b"200" in buf.split(b"\r\n")[0] and b"text/event-stream" in buf
    finally:
        s.close()


def test_get_without_sse_accept_is_405(http_env):
    code, _, _, _ = req(http_env["port"], "GET", "/mcp", headers={"Accept": "application/json"})
    assert code == 405


def test_healthz(http_env):
    code, _, r, _ = req(http_env["port"], "GET", "/healthz")
    assert code == 200 and r == {"status": "ok"}


def test_cli_http_subprocess_end_to_end(tmp_path):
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
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    proc = subprocess.Popen(
        [sys.executable, "-m", "foreman.cli", "mcp", "--http", "--port", str(port)],
        cwd=str(REPO),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
    )
    try:
        deadline = time.time() + 20
        while True:
            try:
                code, _, _, _ = req(port, "GET", "/healthz")
                break
            except OSError:
                assert time.time() < deadline, "server never came up: " + (
                    proc.stderr.read() if proc.poll() is not None else ""
                )
                time.sleep(0.2)
        code, h, r, _ = rpc(
            port,
            "initialize",
            {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "t", "version": "0"},
            },
        )
        assert code == 200 and h.get("mcp-session-id")
        sid = h["mcp-session-id"]
        code, _, r, _ = rpc(
            port,
            "tools/call",
            {"name": "kb_search", "arguments": {"query": "redis timeout"}},
            session=sid,
        )
        assert "redis.md" in r["result"]["content"][0]["text"]
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=10)
        for stream in (proc.stdout, proc.stderr):
            if stream:
                stream.close()


def test_cli_non_loopback_without_token_refused(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    (home / "config.toml").write_text("github = false\n", encoding="utf-8")
    env = {
        **os.environ,
        "FOREMAN_HOME": str(home),
        "OPENROUTER_API_KEY": "",
        "PYTHONIOENCODING": "utf-8",
    }
    env.pop("FOREMAN_MCP_TOKEN", None)
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "foreman.cli",
            "mcp",
            "--http",
            "--bind",
            "0.0.0.0",
            "--port",
            "8799",
        ],
        cwd=str(REPO),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
    )
    assert proc.returncode == 2 and "needs --token" in proc.stderr


def test_oversized_body_is_rejected(http_env):
    port = http_env["port"]
    code, _, r, _ = rpc(port, "ping", params={"pad": "x" * (1024 * 1024 + 1)})
    assert code == 413 and r["error"]["code"] == -32600


def test_ipv6_loopback_host_is_allowed(http_env):
    port = http_env["port"]
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    try:
        c.request(
            "POST",
            "/mcp",
            body=json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping"}),
            headers={**ACCEPT, "Host": f"[::1]:{port}"},
        )
        assert c.getresponse().status == 200
    finally:
        c.close()
