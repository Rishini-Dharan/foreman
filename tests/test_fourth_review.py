"""Findings of the fourth self-review (December 2026)."""

import json
import os
import socket
import sqlite3
import sys
import threading
import time
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from foreman import agent, auth, cli, dashboard, mcp_proxy, policy, proactive
from foreman.connectors import gather
from foreman.connectors.github import MAX_FOUND, GitHubConnector
from foreman.errors import CommandNotFound, ContextTooLong, PortInUse
from foreman.mcp_server import Server, serve_http
from foreman.redact import redact_secrets
from foreman.runtime import Runtime
from foreman.store import Store

# --- 1. a webhook that takes the alert and answers with a redirect ---


@pytest.mark.parametrize(
    ("code", "location", "delivered"),
    [
        (302, "/result?id=1", True),  # took the message, its answer is over there
        (302, "https://hooks.example/hook", False),  # the same page at another address
        (302, "/hook/", False),
        (301, "/elsewhere", False),
        (307, "/elsewhere", False),
    ],
)
def test_a_webhook_that_answers_with_a_redirect(capsys, code, location, delivered):
    class Hook(BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            self.send_response(code)
            self.send_header("Location", location)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *a):
            pass

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Hook)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        url = f"http://127.0.0.1:{srv.server_address[1]}/hook"
        assert proactive.notify_webhook(proactive.Alert("k", "t", "b"), url) is delivered
    finally:
        srv.shutdown()
        srv.server_close()
    out = capsys.readouterr().out
    assert str(code) in out and "/hook" not in out


# --- 2. a busy database and the lease a crash left behind ---


def _resume_while_locked(tmp_path, expires_in):
    with Store(tmp_path / "f.db") as store:
        rt = Runtime(store.db, busy_timeout=1000)
        rid = rt.create("x", "q")
        rt._set(rid, "needs_attention", error="stopped")
        now = time.time()
        store.db.execute(
            "INSERT INTO run_leases VALUES (?,?,?,?)", (rid, "other", now - 90, now + expires_in)
        )
        store.db.commit()
        other = sqlite3.connect(tmp_path / "f.db", isolation_level=None, check_same_thread=False)
        other.execute("BEGIN IMMEDIATE")
        timer = threading.Timer(0.3, lambda: other.execute("COMMIT"))
        timer.start()
        status = rt.execute(rid, lambda ctx: "ok").status
        timer.join()
        other.close()
        return status


def test_a_run_continues_after_a_crash_although_the_database_was_locked(tmp_path):
    assert _resume_while_locked(tmp_path, -60) == "done"


def test_a_live_lease_is_left_alone_while_the_database_is_locked(tmp_path):
    assert _resume_while_locked(tmp_path, 60) == "needs_attention"


# --- 3 and 8. every refusal arrives, and does not wait for long ---


@pytest.fixture
def ports(tmp_path):
    app = dashboard.App(tmp_path / "f.db", tmp_path)
    with app.connect() as c:
        reader, _ = auth.AuthStore(c).token_create("u", "n", {"read"})
    with Store(tmp_path / "f.db") as store:
        dash = dashboard.serve(app, 0)
        threading.Thread(target=dash.serve_forever, daemon=True).start()
        mcp = serve_http(Server([], Runtime(store.db), policy.Policy()), port=0, token="t")
        yield {
            "dash": dash.server_address[1],
            "mcp": mcp.server_address[1],
            "reader": reader,
            "app": app.token,
        }
        for httpd in (dash, mcp):
            httpd.shutdown()
            httpd.server_close()


@pytest.mark.parametrize(
    ("server", "request_line", "headers", "status"),
    [
        ("dash", "POST /nope", "", 404),
        ("dash", "POST /api/approvals/1", "X-Foreman-Token: {reader}\r\n", 403),
        ("dash", "POST /api/approvals/1", "X-Foreman-Token: {app}\r\n", 415),
        ("dash", "POST /auth/logout", "", 302),
        ("mcp", "POST /nope", "", 404),
        ("mcp", "DELETE /nope", "", 404),
        ("mcp", "POST /mcp", "Authorization: Bearer t\r\nAccept: text/html\r\n", 406),
    ],
)
def test_every_refusal_arrives_although_the_body_comes_late(
    ports, server, request_line, headers, status
):
    port = ports[server]
    with socket.create_connection(("127.0.0.1", port), timeout=10) as conn:
        head = f"{request_line} HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n{headers.format(**ports)}"
        conn.sendall(f"{head}Content-Length: 40\r\n\r\n".encode())
        time.sleep(0.2)
        conn.sendall(b"x" * 40)
        time.sleep(0.2)
        assert int(conn.recv(100).split()[1]) == status


@pytest.mark.parametrize("trickle", [False, True])
def test_a_refused_client_that_never_sends_its_body_is_answered_soon(ports, trickle):
    port = ports["mcp"]
    with socket.create_connection(("127.0.0.1", port), timeout=8) as conn:
        head = f"POST /mcp HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nContent-Length: 4000\r\n\r\n"
        conn.sendall(head.encode())
        stop = threading.Event()

        def drip():
            while trickle and not stop.wait(0.3):
                try:
                    conn.sendall(b"x")
                except OSError:
                    return

        sender = threading.Thread(target=drip)
        sender.start()
        try:
            assert conn.recv(100).split()[1] == b"403"
        finally:
            stop.set()
            sender.join(5)


# --- 4 and 9. names of secrets ---


@pytest.mark.parametrize(
    "text",
    [
        '{"clientSecret": "abc123xyz"}',
        '{"accessToken":"abc123xyz"}',
        "refreshToken=abc123xyz",
        "secretAccessKey: abc123xyz",
        "secret_key=abc123xyz",
        "private_key=abc123xyz",
        "privateKey: abc123xyz",
        '{"private_key": "-----BEGIN PRIVATE KEY-----\\nabc123xyz\\n-----END PRIVATE KEY-----"}',
        "-----BEGIN RSA PRIVATE KEY-----\nabc123xyz and the log was cut here",
        "auth_token=123456",
        "token: 123456",
    ],
)
def test_more_names_of_secrets_are_hidden(text):
    out = redact_secrets(text)
    assert "abc123xyz" not in out and "123456" not in out and "[REDACTED]" in out


@pytest.mark.parametrize(
    "text",
    ["max_token 4096", "next_token = 5", "maxToken: 4096", "prompt_tokens: 512", "monkeyToken"],
)
def test_counts_stay_readable(text):
    assert redact_secrets(text) == text


# --- 5. one port, one server ---


@pytest.mark.parametrize(
    ("first", "second"),
    [("127.0.0.1", "0.0.0.0"), ("0.0.0.0", "127.0.0.1"), ("127.0.0.1", "127.0.0.1")],
)
def test_a_second_server_on_the_port_is_refused(tmp_path, first, second):
    app = dashboard.App(tmp_path / "f.db", tmp_path)
    one = dashboard.serve(app, 0, first)
    try:
        with pytest.raises(PortInUse):
            dashboard.serve(app, one.server_address[1], second).server_close()
    finally:
        one.server_close()


def test_a_server_can_restart_on_its_port_at_once(tmp_path):
    app = dashboard.App(tmp_path / "f.db", tmp_path)
    port = 0
    clients = []
    for _ in range(3):
        httpd = dashboard.serve(app, port)
        port = httpd.server_address[1]
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        conn = socket.create_connection(("127.0.0.1", port), timeout=5)
        conn.sendall(f"GET /healthz HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n\r\n".encode())
        assert b"200" in conn.recv(100)
        clients.append(conn)  # still open on this side: the server closed first
        httpd.shutdown()
        httpd.server_close()
    for conn in clients:
        conn.close()


# --- 6. the newest results are too long together ---


def _conversation(sizes, question="q"):
    calls = [
        {"id": str(i), "type": "function", "function": {"name": "t", "arguments": "{}"}}
        for i in range(len(sizes))
    ]
    results = [
        {"role": "tool", "tool_call_id": str(i), "content": agent.wrap_untrusted("x" * n)}
        for i, n in enumerate(sizes)
    ]
    return [
        {"role": "system", "content": "s"},
        {"role": "user", "content": question},
        {"role": "assistant", "content": "", "tool_calls": calls},
        *results,
    ]


def test_new_results_that_are_too_long_together_are_cut_and_not_refused():
    messages = _conversation([100, 40_000, 30_000, 2_000])
    sent = agent.fit(messages, 20_000)
    assert sum(agent._size(m) for m in sent) <= 20_000
    small, big, bigger, middle = (m["content"] for m in sent[3:])
    assert (small, middle) == (messages[3]["content"], messages[6]["content"])
    assert len(big) > 7_000 and len(bigger) > 7_000, "the room is used"
    assert all("[shortened:" in m and m.endswith("</tool_output>") for m in (big, bigger))
    assert [m.get("tool_call_id") for m in sent] == [m.get("tool_call_id") for m in messages]


@pytest.mark.parametrize("messages", [_conversation([100], "q" * 9_000), _conversation([900] * 20)])
def test_what_cannot_be_cut_is_still_refused(messages):
    with pytest.raises(ContextTooLong):
        agent.fit(messages, 5_000)


# --- 7. alerts have a limit too ---


@pytest.mark.parametrize("alerts_only", [True, False])
@pytest.mark.parametrize("query", ["--review-requested=@me", "--checks=failure"])
def test_a_full_page_of_alerts_is_reported(monkeypatch, query, alerts_only):
    def found(*asked):
        return [
            {
                "title": "t",
                "url": f"https://github.com/a/b/pull/{i}",
                "state": "open",
                "updatedAt": "2026-12-26T10:00:00Z",
                "createdAt": "2026-12-26T10:00:00Z",
                "repository": {"nameWithOwner": "a/b"},
                "number": i,
            }
            for i in range(MAX_FOUND if query in asked else 0)
        ]

    hub = GitHubConnector()
    monkeypatch.setattr(hub, "available", lambda: (True, ""))
    monkeypatch.setattr(hub, "_search", found)
    monkeypatch.setattr(hub, "_requested_at", dict)
    events, errors = gather([hub], datetime(2026, 12, 25, tzinfo=UTC), alerts_only=alerts_only)
    assert len(events) == MAX_FOUND
    assert str(MAX_FOUND) in errors["github"]


# --- 10. `foreman mcp --http` uses the configured port ---


@pytest.mark.parametrize(("given", "port"), [([], 9911), (["--port", "9922"], 9922)])
def test_mcp_http_uses_the_configured_port(tmp_path, monkeypatch, given, port):
    monkeypatch.setenv("FOREMAN_HOME", str(tmp_path))
    monkeypatch.setenv("FOREMAN_MCP_PORT", "9911")
    seen = []

    def stop(server, host, port, *rest):
        seen.append(port)
        raise KeyError("stop here")

    monkeypatch.setattr("foreman.mcp_server.serve_http", stop)
    monkeypatch.setattr(sys, "argv", ["foreman", "mcp", "--http", *given])
    with pytest.raises(KeyError):
        cli.main()
    assert seen == [port]


# --- 11. starting the wrapped server ---


@pytest.mark.skipif(os.name != "nt", reason="only Windows starts scripts by extension")
def test_the_proxy_finds_a_command_script(tmp_path, monkeypatch):
    (tmp_path / "echoer.py").write_text(
        "import sys, json\n"
        "for line in sys.stdin:\n"
        "    print(json.dumps({'id': json.loads(line)['id'], 'result': sys.argv[1:]}),"
        " flush=True)\n"
    )
    (tmp_path / "tool-xyz.cmd").write_text(f'@"{sys.executable}" "%~dp0echoer.py" %*\n')
    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ['PATH']}")
    client = mcp_proxy.StdioMCPClient(["tool-xyz", "a b", "c"], response_timeout=20)
    monkeypatch.setattr(sys, "stderr", sys.__stderr__)
    client.start()
    try:
        client.proc.stdin.write(json.dumps({"id": 1}) + "\n")
        client.proc.stdin.flush()
        assert json.loads(client.proc.stdout.readline())["result"] == ["a b", "c"]
    finally:
        client.close()
    assert client.proc is None or client.proc.poll() is not None


def test_a_file_that_is_no_program_is_one_line(tmp_path, monkeypatch):
    broken = tmp_path / "broken.exe"
    broken.write_text("not a program")
    broken.chmod(0o755)
    monkeypatch.setattr(sys, "stderr", sys.__stderr__)
    with pytest.raises(CommandNotFound, match="broken"):
        mcp_proxy.StdioMCPClient([str(broken)]).start()
