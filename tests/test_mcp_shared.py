"""Tests for the shared MCP HTTP server (foreman mcp-serve).

Covers:
- Two clients calling tools concurrently
- Bad token rejected
- Bad Host header rejected
- Stdio mode still works (existing tests cover this, but we verify the server can start)
- Port check idempotency
- Token generation and reuse
"""

import http.client
import json
import os
import socket
import sqlite3
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from foreman import config
from foreman import policy as pol
from foreman.events import Tool
from foreman.mcp_server import Server, check_port_free, serve_http
from foreman.runtime import Runtime

REPO = Path(__file__).resolve().parent.parent
ACCEPT = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}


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


def rpc(port, method, params=None, id=1, session=None, extra_headers=None, token=None):
    h = dict(ACCEPT)
    if session:
        h["Mcp-Session-Id"] = session
    if token:
        h["Authorization"] = f"Bearer {token}"
    h.update(extra_headers or {})
    body = {"jsonrpc": "2.0", "id": id, "method": method, "params": params or {}}
    return req(port, "POST", "/mcp", body=body, headers=h)


def make_server_with_token(token: str | None = None):
    """Create a test server with optional token."""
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
    return httpd, written, conn, srv


# --- Fixtures ---


@pytest.fixture
def shared_server():
    """A shared HTTP server with a token."""
    httpd, written, conn, srv = make_server_with_token("test-token-123")
    port = httpd.server_address[1]
    yield {
        "port": port,
        "written": written,
        "token": "test-token-123",
        "httpd": httpd,
        "conn": conn,
        "srv": srv,
    }
    httpd.shutdown()
    httpd.server_close()
    conn.close()


@pytest.fixture
def shared_server_no_token():
    """A shared HTTP server WITHOUT a token (loopback default)."""
    httpd, written, conn, srv = make_server_with_token(None)
    port = httpd.server_address[1]
    yield {
        "port": port,
        "written": written,
        "token": None,
        "httpd": httpd,
        "conn": conn,
        "srv": srv,
    }
    httpd.shutdown()
    httpd.server_close()
    conn.close()


# --- Tests ---


def test_shared_server_two_clients_concurrent(shared_server):
    """Two clients can call tools concurrently on the shared server."""
    port = shared_server["port"]
    token = shared_server["token"]

    # Client 1: initialize and get session
    code, h, r, _ = rpc(port, "initialize", {"protocolVersion": "2025-06-18"}, token=token)
    assert code == 200
    sid1 = h.get("mcp-session-id")
    assert sid1

    # Client 2: initialize and get session
    code, h, r, _ = rpc(port, "initialize", {"protocolVersion": "2025-06-18"}, token=token)
    assert code == 200
    sid2 = h.get("mcp-session-id")
    assert sid2
    assert sid1 != sid2

    # Both clients call read_x concurrently
    def call_read(sid, results, idx):
        code, _, r, _ = rpc(
            port, "tools/call", {"name": "read_x", "arguments": {}}, session=sid, token=token
        )
        results[idx] = (code, r)

    results = [None, None]
    t1 = threading.Thread(target=call_read, args=(sid1, results, 0))
    t2 = threading.Thread(target=call_read, args=(sid2, results, 1))
    t1.start()
    t2.start()
    t1.join()
    t2.join()

    # Both should succeed
    assert results[0][0] == 200
    assert results[0][1]["result"]["content"][0]["text"] == "x-data"
    assert results[1][0] == 200
    assert results[1][1]["result"]["content"][0]["text"] == "x-data"


def test_shared_server_bad_token_rejected(shared_server):
    """Requests with wrong token are rejected with 403."""
    port = shared_server["port"]

    # No token
    code, _, r, _ = rpc(port, "ping", token="wrong-token")
    assert code == 403

    # Wrong token
    code, _, r, _ = rpc(port, "ping", token="definitely-wrong")
    assert code == 403

    # Valid token works
    code, _, r, _ = rpc(port, "ping", token="test-token-123")
    assert code == 200
    assert r["result"] == {}


def test_shared_server_bad_host_rejected(shared_server):
    """Requests with foreign Host header are rejected with 403."""
    port = shared_server["port"]
    token = shared_server["token"]

    c = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    try:
        c.request(
            "POST",
            "/mcp",
            body=json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping"}),
            headers={**ACCEPT, "Host": "evil.example:9999", "Authorization": f"Bearer {token}"},
        )
        assert c.getresponse().status == 403
    finally:
        c.close()

    # Valid host works
    code, _, r, _ = rpc(port, "ping", token=token)
    assert code == 200


def test_shared_server_bad_origin_rejected(shared_server):
    """Requests with foreign Origin header are rejected with 403."""
    port = shared_server["port"]
    token = shared_server["token"]

    code, _, _, _ = rpc(port, "ping", token=token, extra_headers={"Origin": "https://evil.example"})
    assert code == 403


def test_shared_server_port_check_idempotent():
    """check_port_free returns False when port is in use."""
    import sqlite3

    # Create a server on a random port
    conn = sqlite3.connect(":memory:", check_same_thread=False)
    tools = [Tool("test", "Test.", {"type": "object"}, lambda: "ok")]
    srv = Server(tools, Runtime(conn), pol.Policy())
    httpd = serve_http(srv, "127.0.0.1", 0, None)
    port = httpd.server_address[1]

    try:
        # Port should be in use
        assert not check_port_free("127.0.0.1", port)
    finally:
        httpd.shutdown()
        httpd.server_close()
        conn.close()

    # After shutdown, port should be free
    time.sleep(0.1)  # allow OS to release
    assert check_port_free("127.0.0.1", port)


def test_shared_server_token_generation(tmp_path):
    """Config.get_or_create_mcp_token generates and reuses token."""
    # Create a config with a custom home
    home = tmp_path / "foreman_home"
    home.mkdir()
    token_file = home / "mcp_token"

    # Mock the home function
    import foreman.config as config_mod

    original_home = config_mod.home

    try:
        config_mod.home = lambda: home

        cfg = config.Config()
        cfg.mcp_token_path = str(token_file)

        # First call generates token
        token1 = cfg.get_or_create_mcp_token()
        assert len(token1) > 20
        assert token_file.exists()
        assert token_file.read_text().strip() == token1

        # Second call reuses token
        token2 = cfg.get_or_create_mcp_token()
        assert token1 == token2

        # Token file is readable
        content = token_file.read_text().strip()
        assert content == token1
    finally:
        config_mod.home = original_home


def test_shared_server_stdio_still_works(tmp_path):
    """The stdio MCP server still works (subprocess test)."""
    home, vault = tmp_path / "home", tmp_path / "vault"
    home.mkdir()
    vault.mkdir()
    (vault / "note.md").write_text("test content", encoding="utf-8")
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
            "params": {"name": "kb_search", "arguments": {"query": "test"}},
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
    assert set(replies.keys()) == {1, 2, 3}
    assert "note.md" in replies[3]["result"]["content"][0]["text"]


def test_shared_server_approval_flow(shared_server):
    """Approval flow works over shared HTTP server."""
    port = shared_server["port"]
    token = shared_server["token"]
    written = shared_server["written"]
    conn = shared_server["conn"]

    # Initialize
    code, h, r, _ = rpc(port, "initialize", {"protocolVersion": "2025-06-18"}, token=token)
    assert code == 200
    sid = h.get("mcp-session-id")
    assert sid

    # Call write tool -> should return pending approval
    code, _, r, _ = rpc(
        port,
        "tools/call",
        {"name": "write_x", "arguments": {"v": "test-value"}},
        session=sid,
        token=token,
    )
    assert code == 200
    assert "Pending approval #1" in r["result"]["content"][0]["text"]
    assert written == []  # Not executed yet

    # The approval should exist in the server's database connection
    from foreman.runtime import Runtime

    rt = Runtime(conn)
    approvals = rt.pending_approvals()
    assert len(approvals) == 1
    assert approvals[0][2] == "write_x"  # tool name


def test_shared_server_sse_stream(shared_server):
    """SSE stream opens correctly."""
    port = shared_server["port"]
    token = shared_server["token"]

    # Initialize to get session
    code, h, r, _ = rpc(port, "initialize", {"protocolVersion": "2025-06-18"}, token=token)
    assert code == 200
    sid = h.get("mcp-session-id")

    # Open SSE stream
    s = socket.create_connection(("127.0.0.1", port), timeout=5)
    try:
        host = f"127.0.0.1:{port}".encode()
        s.sendall(
            b"GET /mcp HTTP/1.1\r\nHost: "
            + host
            + b"\r\nAccept: text/event-stream\r\nMcp-Session-Id: "
            + sid.encode()
            + b"\r\nAuthorization: Bearer "
            + token.encode()
            + b"\r\n\r\n"
        )
        buf = b""
        while b": connected" not in buf:
            chunk = s.recv(4096)
            assert chunk, "stream closed before greeting"
            buf += chunk
        assert b"200" in buf.split(b"\r\n")[0]
        assert b"text/event-stream" in buf
    finally:
        s.close()


def test_shared_server_healthz(shared_server):
    """Health check endpoint works (with the token; see test_healthz_requires_token)."""
    port = shared_server["port"]
    code, _, r, _ = req(
        port, "GET", "/healthz", headers={"Authorization": f"Bearer {shared_server['token']}"}
    )
    assert code == 200
    assert r == {"status": "ok"}


def test_shared_server_delete_session(shared_server):
    """DELETE /mcp terminates session."""
    port = shared_server["port"]
    token = shared_server["token"]

    # Initialize
    code, h, r, _ = rpc(port, "initialize", {"protocolVersion": "2025-06-18"}, token=token)
    assert code == 200
    sid = h.get("mcp-session-id")

    # Delete session
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    try:
        c.request(
            "DELETE",
            "/mcp",
            headers={"Mcp-Session-Id": sid, "Authorization": f"Bearer {token}"},
        )
        assert c.getresponse().status == 204
    finally:
        c.close()

    # Session should be gone
    code, _, r, _ = rpc(port, "ping", session=sid, token=token)
    assert code == 404


def test_shared_server_batch_requests(shared_server):
    """Batch JSON-RPC requests work."""
    port = shared_server["port"]
    token = shared_server["token"]

    code, h, r, _ = rpc(port, "initialize", {"protocolVersion": "2025-06-18"}, token=token)
    assert code == 200
    sid = h.get("mcp-session-id")

    batch = [
        {"jsonrpc": "2.0", "id": 1, "method": "ping"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
    ]
    code, _, r, _ = req(
        port,
        "POST",
        "/mcp",
        body=batch,
        headers={**ACCEPT, "Mcp-Session-Id": sid, "Authorization": f"Bearer {token}"},
    )
    assert code == 200
    assert isinstance(r, list)
    assert r[0]["result"] == {}
    assert "tools" in r[1]["result"]


def test_shared_server_oversized_body_rejected(shared_server):
    """Oversized request bodies are rejected with 413."""
    port = shared_server["port"]
    token = shared_server["token"]

    code, _, r, _ = rpc(port, "ping", params={"pad": "x" * (1024 * 1024 + 1)}, token=token)
    assert code == 413
    assert r["error"]["code"] == -32600


def test_shared_server_config_port_respected(tmp_path):
    """Config mcp_port is respected."""
    home = tmp_path / "foreman_home"
    home.mkdir()
    (home / "config.toml").write_text("mcp_port = 9999\n", encoding="utf-8")

    import foreman.config as config_mod

    original_home = config_mod.home

    try:
        config_mod.home = lambda: home
        cfg = config.load()
        assert cfg.mcp_port == 9999
    finally:
        config_mod.home = original_home


def test_healthz_requires_token_when_configured(shared_server):
    """/healthz must not answer unauthenticated probes once a token is configured."""
    port = shared_server["port"]
    code, _, _, _ = req(port, "GET", "/healthz")
    assert code == 403
    code, _, _, _ = req(port, "GET", "/healthz", headers={"Authorization": "Bearer wrong"})
    assert code == 403
    code, _, r, _ = req(
        port, "GET", "/healthz", headers={"Authorization": f"Bearer {shared_server['token']}"}
    )
    assert code == 200 and r == {"status": "ok"}


def test_healthz_open_when_no_token_configured(shared_server_no_token):
    """Loopback default without a token keeps /healthz open (no auth configured)."""
    code, _, r, _ = req(shared_server_no_token["port"], "GET", "/healthz")
    assert code == 200 and r == {"status": "ok"}


def test_two_processes_share_wal_database(tmp_path):
    """Two real processes (two stdio-style clients) write one WAL file concurrently.

    In-memory tests cannot catch cross-process lock errors, so this uses a real file.
    """
    from foreman.db import connect_db

    db_path = tmp_path / "shared.db"
    # Create the schema in the parent first, so the children only race on writes.
    parent = Runtime(connect_db(str(db_path), check_same_thread=False))
    assert parent.db.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"

    script = (
        "import sys\n"
        "from foreman.db import connect_db\n"
        "from foreman.runtime import Runtime\n"
        "path, tag, n = sys.argv[1], sys.argv[2], int(sys.argv[3])\n"
        "rt = Runtime(connect_db(path, check_same_thread=False))\n"
        "for i in range(n):\n"
        "    rt.create('wal-test', f'{tag}-{i}', owner=tag)\n"
        "print('ok')\n"
    )
    n = 40
    procs = [
        subprocess.Popen(
            [sys.executable, "-c", script, str(db_path), tag, str(n)],
            cwd=REPO,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        for tag in ("a", "b")
    ]
    outputs = [p.communicate(timeout=120) for p in procs]
    for p, (out, err) in zip(procs, outputs, strict=True):
        assert p.returncode == 0, f"child failed: {err}"
        assert "ok" in out
    count = parent.db.execute("SELECT COUNT(*) FROM runs2").fetchone()[0]
    assert count == 2 * n


def test_startup_task_command_is_cmd_safe(tmp_path):
    """The scheduled-task command uses double quotes; single quotes break cmd.exe."""
    from foreman.commands.mcp_serve import _quote_cmd

    quoted = _quote_cmd(["C:\\Program Files\\Python312\\python.exe", "-m", "foreman.cli"])
    assert quoted == '"C:\\Program Files\\Python312\\python.exe" -m foreman.cli'
