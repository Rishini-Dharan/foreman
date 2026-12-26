"""Regressions for the December 2026 self-review: shared use, limits, timeouts, redirects."""

import http.client
import json
import logging
import random
import socket
import sqlite3
import threading
import time
import urllib.error
from argparse import Namespace
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from foreman import auth, config, memory
from foreman import policy as pol
from foreman.commands import common, mcp_serve
from foreman.connectors import browser, jira
from foreman.connectors.git import GitConnector
from foreman.dashboard import App, serve
from foreman.events import Tool
from foreman.gateway import Gateway, Provider, _http_post
from foreman.mcp_server import Server, serve_http
from foreman.memory import Memory
from foreman.redact import redact_secrets
from foreman.runtime import Runtime
from foreman.shaping import shape_diff
from foreman.store import Store


@pytest.fixture
def store():
    with Store() as s:
        Runtime(s.db)
        auth.AuthStore.ensure_schema(s.db)
        yield s


@pytest.fixture
def start():
    """Run HTTP servers for one test."""
    running = []

    def go(httpd):
        threading.Thread(target=httpd.serve_forever, args=(0.05,), daemon=True).start()
        running.append(httpd)
        return httpd.server_address[1]

    yield go
    for httpd in running:
        httpd.shutdown()
        httpd.server_close()


def finished(rt, text, owner=None):
    rid = rt.create("ask", "a question", owner=owner)
    rt.execute(rid, lambda ctx: text)
    return rid


def text_of(reply):
    return reply["content"][0]["text"]


def get(port, path, **headers):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    try:
        conn.request("GET", path, headers=headers)
        resp = conn.getresponse()
        return resp.status, resp.read()
    finally:
        conn.close()


# --- memory belongs to whoever owns the run ----------------------------------------------


def test_memory_search_hides_answers_of_other_users(store):
    rt = Runtime(store.db)
    finished(rt, "zebra budget of alice", owner="alice")
    finished(rt, "zebra budget of the terminal")
    mem = Memory(store.db, lambda texts: [[1.0, 0.0] for _ in texts])
    mem.index_runs()
    server = Server([mem.tool()], rt, pol.Policy())

    def found(owner):
        return text_of(server.call("memory_search", {"query": "zebra budget"}, owner=owner))

    assert "alice" not in found("bob") and "terminal" not in found("bob")
    assert "alice" in found("alice") and "terminal" not in found("alice")
    assert "alice" in found(None) and "terminal" in found(None)


def test_the_operator_keeps_unowned_answers(store):
    rt = Runtime(store.db)
    finished(rt, "zebra of alice", owner="alice")
    finished(rt, "zebra of the terminal")
    mem = Memory(store.db, operator="me")
    mem.index_runs()
    found = [h.text for h in mem.search("zebra", owner="me")]
    assert found == ["zebra of the terminal"]


def test_a_model_cannot_choose_the_owner(store):
    rt = Runtime(store.db)
    finished(rt, "zebra of alice", owner="alice")
    mem = Memory(store.db)
    mem.index_runs()
    server = Server([mem.tool()], rt, pol.Policy())
    reply = server.call("memory_search", {"query": "zebra", "owner": "alice"}, owner="bob")
    assert "of alice" not in text_of(reply)


# --- a removed user loses access ----------------------------------------------------------


def test_removing_a_user_ends_their_session_and_tokens(tmp_path):
    def app(allowed):
        return App(tmp_path / "f.db", tmp_path, oidc=auth.OIDC("http://i", "c", allowed=allowed))

    before = app(["u1@x.com"])
    with before.connect() as c:
        users = auth.AuthStore(c)
        users.upsert_user("u1", "u1@x.com", email_verified=True)
        token, _ = users.token_create("u1", "ci")
        made_by_operator, _ = users.token_create("robot", "ci")
        sid = users.session_create("u1")[0]
    cookie = {"Cookie": f"{auth.SESSION_COOKIE}={sid}"}
    assert before.principal({"X-Foreman-Token": token}, {}, write=True)
    assert before.session_info(cookie)

    after = app(["other@x.com"])
    assert after.principal({"X-Foreman-Token": token}, {}, write=True) is None
    assert after.session_info(cookie) is None and after.principal(cookie, {}) is None
    # the operator made this one for a name that never signs in; only revoking ends it
    assert after.principal({"X-Foreman-Token": made_by_operator}, {}, write=True)


def test_an_unverified_email_does_not_keep_access(store):
    users = auth.AuthStore(store.db, may_use=auth.OIDC("http://i", "c", allowed=["@x.com"]).may_use)
    users.upsert_user("u1", "u1@x.com", email_verified=False)
    assert users.token_lookup(users.token_create("u1", "ci")[0]) is None


def test_users_table_from_an_older_version_is_upgraded():
    db = sqlite3.connect(":memory:")
    db.execute(
        "CREATE TABLE users (sub TEXT PRIMARY KEY, email TEXT, name TEXT, created REAL, "
        "last_login REAL)"
    )
    db.execute("INSERT INTO users VALUES ('u1','u1@x.com','',1,1)")
    auth.AuthStore.ensure_schema(db)
    users = auth.AuthStore(db, may_use=auth.OIDC("http://i", "c", allowed=["u1@x.com"]).may_use)
    assert users.token_lookup(users.token_create("u1", "ci")[0])
    db.close()


def test_command_line_tokens_expire_by_default(monkeypatch):
    from foreman import cli

    seen = []
    monkeypatch.setattr(cli, "cmd_token", lambda args: seen.append(args.expires_days) or 0)
    cli.main(["token", "create", "--name", "a"])
    cli.main(["token", "create", "--name", "a", "--expires-days", "0"])
    assert seen == [90, 0]


# --- the dashboard always answers ---------------------------------------------------------


def test_a_half_written_eval_line_is_skipped(tmp_path):
    (tmp_path / "eval_history.jsonl").write_text('{"ts": 1}\n[]\n{"ts": "20')
    assert App(tmp_path / "f.db", tmp_path).eval_history() == [{"ts": 1}]


def test_an_unexpected_error_gets_a_json_answer(tmp_path, start, monkeypatch, capfd):
    app = App(tmp_path / "f.db", tmp_path)
    port = start(serve(app, 0))
    monkeypatch.setattr(app, "summary", lambda *a: 1 / 0)
    status, body = get(port, "/api/summary", **{"X-Foreman-Token": app.token})
    assert status == 500 and "error" in json.loads(body)
    assert "division" not in body.decode() and "ZeroDivisionError" in capfd.readouterr().err


def test_approvals_and_interrupted_writes_come_in_pages(tmp_path, start):
    app = App(tmp_path / "f.db", tmp_path)
    with app.connect() as c:
        rt = Runtime(c)
        for i in range(5):
            rt.execute(rt.create("x", "y"), lambda ctx, i=i: str(ctx.approval("t", {"i": i})))
    port, token = start(serve(app, 0)), {"X-Foreman-Token": app.token}
    page = json.loads(get(port, "/api/approvals?n=2&offset=2", **token)[1])
    assert [a["args"]["i"] for a in page] == [2, 3]
    assert len(json.loads(get(port, "/api/approvals", **token)[1])) == 5
    assert get(port, "/api/approvals?n=x", **token)[0] == 400
    assert json.loads(get(port, "/api/interrupted?n=2", **token)[1]) == []


def test_an_api_token_does_not_work_in_the_url(tmp_path):
    app = App(tmp_path / "f.db", tmp_path)
    with app.connect() as c:
        users = auth.AuthStore(c)
        users.upsert_user("u")
        token, _ = users.token_create("u", "ci")
    assert app.principal({}, {"t": [token]}) is None
    assert app.principal({"X-Foreman-Token": token}, {})
    assert app.principal({}, {"t": [app.token]})  # EventSource cannot send a header


def test_the_dashboard_accepts_ipv6_loopback(tmp_path, start):
    port = start(serve(App(tmp_path / "f.db", tmp_path), 0))
    assert get(port, "/healthz", Host=f"[::1]:{port}")[0] == 200
    assert get(port, "/healthz", Host="evil.example")[0] == 421


# --- clients that hold connections ----------------------------------------------------------


def closes_silent_clients(httpd, port):
    httpd.RequestHandlerClass.timeout = 0.3
    with socket.create_connection(("127.0.0.1", port), timeout=5) as s:
        s.sendall(b"GET / HTTP/1.1\r\n")
        return s.recv(1) == b""


def test_silent_clients_are_dropped(tmp_path, start, store):
    dash = serve(App(tmp_path / "f.db", tmp_path), 0)
    assert 0 < dash.RequestHandlerClass.timeout <= 60
    assert closes_silent_clients(dash, start(dash))
    mcp = serve_http(Server([], Runtime(store.db), pol.Policy()), port=0)
    try:
        assert 0 < mcp.RequestHandlerClass.timeout <= 60
        assert closes_silent_clients(mcp, mcp.server_address[1])
    finally:
        mcp.shutdown()
        mcp.server_close()


def test_open_streams_are_limited(tmp_path, start, store, monkeypatch):
    monkeypatch.setattr("foreman.web.MAX_STREAMS", 1)
    app = App(tmp_path / "f.db", tmp_path)
    dash = start(serve(app, 0))
    mcp = serve_http(Server([], Runtime(store.db), pol.Policy()), port=0)
    try:
        for port, path, headers in (
            (dash, "/api/stream", {"X-Foreman-Token": app.token}),
            (mcp.server_address[1], "/mcp", {"Accept": "text/event-stream"}),
        ):
            first = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            first.request("GET", path, headers=headers)
            opened = first.getresponse()
            assert opened.status == 200
            assert get(port, path, **headers)[0] == 503
            opened.close()
            first.close()
    finally:
        mcp.shutdown()
        mcp.server_close()


# --- the MCP server -------------------------------------------------------------------------


def test_an_approval_decided_at_once_is_not_an_error(store):
    rt = Runtime(store.db)
    server = Server([Tool("w", "d", {}, lambda: "x", writes=True)], rt, pol.Policy())
    listed = rt.pending_approvals

    def decided_meanwhile(*args, **kw):
        for row in listed():
            rt.decide(row[0], True)
        return listed(*args, **kw)

    rt.pending_approvals = decided_meanwhile
    reply = server.handle(
        {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "w"}}
    )
    assert "Do not retry" in text_of(reply["result"])


def test_a_wrong_token_is_refused_even_without_a_server_token(store):
    users = auth.AuthStore(store.db)
    users.upsert_user("bob")
    read_only, _ = users.token_create("bob", "ro", ["read"])
    can_run, _ = users.token_create("bob", "run", ["run"])
    mcp = serve_http(Server([], Runtime(store.db), pol.Policy()), port=0, auth=users)
    port = mcp.server_address[1]
    try:
        for token in (read_only, "fm_revoked.x"):
            assert get(port, "/healthz", Authorization=f"Bearer {token}")[0] == 403
        assert get(port, "/healthz", Authorization=f"Bearer {can_run}")[0] == 200
        assert get(port, "/healthz")[0] == 200
    finally:
        mcp.shutdown()
        mcp.server_close()


def test_approvals_tool_checks_its_numbers(store):
    rt = Runtime(store.db)
    for i in range(3):
        rt.execute(rt.create("x", "y"), lambda ctx, i=i: str(ctx.approval("t", {"i": i})))
    ask = common._make_mcp_extra_tools(None, rt, None, None, store)["foreman_approvals"][1]
    assert ask({"limit": "2"}).count("#") == 2 and "3 total" in ask({"limit": 2})
    assert ask({"limit": -1}).count("#") == 1 and ask({"offset": -1}).count("#") == 3
    assert ask({"limit": 100_000}).count("#") == 3
    with pytest.raises(ValueError, match="limit"):
        ask({"limit": "many"})


# --- rules for signed-in users ------------------------------------------------------------------


def test_user_tools_restrict_users_but_not_the_operator(store):
    rt = Runtime(store.db)
    rules = pol.Policy(user_tools={"*": "deny", "gh_*": "allow"}, operator="me")
    tools = [Tool("kb_read", "d", {}, lambda: "secret"), Tool("gh_pr_view", "d", {}, lambda: "pr")]
    standup = {"foreman_standup": ({"name": "foreman_standup"}, lambda args: "day")}
    server = Server(tools, rt, rules, standup)

    def listed(owner):
        reply = server.handle({"id": 1, "method": "tools/list"}, owner)
        return {t["name"] for t in reply["result"]["tools"]}

    assert listed("bob") == {"gh_pr_view", "foreman_run_result"}
    assert listed("me") == listed(None) == {
        "kb_read", "gh_pr_view", "foreman_standup", "foreman_run_result"
    }  # fmt: skip
    assert server.call("kb_read", {}, owner="bob")["isError"]
    assert server.call("foreman_standup", {}, owner="bob")["isError"]
    assert text_of(server.call("gh_pr_view", {}, owner="bob")) == "pr"
    assert text_of(server.call("kb_read", {}, owner="me")) == "secret"


def test_user_tools_never_loosen_a_rule():
    tool = Tool("kb_save", "d", {}, lambda: "", writes=True)
    rules = pol.Policy(tools={"kb_save": "deny"}, user_tools={"*": "allow"})
    assert rules.for_owner("bob").decide(tool, {}) == "deny"
    assert pol.Policy(user_tools={"*": "allow"}).for_owner("bob").decide(tool, {}) == "ask"


def test_user_tools_are_read_and_checked(tmp_path):
    path = tmp_path / "policy.toml"
    path.write_text('[user_tools]\n"kb_*" = "deny"\n')
    assert pol.load(path).user_tools == {"kb_*": "deny"}
    path.write_text('[user_tools]\n"kb_*" = "no"\n')
    with pytest.raises(pol.BadFile):
        pol.load(path)


# --- credentials --------------------------------------------------------------------------------


@pytest.fixture
def redirect(start):
    """A server that redirects to `target`; what arrives at the end is recorded."""
    got = []

    class End(BaseHTTPRequestHandler):
        def do_GET(self):
            got.append(self.headers.get("Authorization"))
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b'{"ok": 1}')

        def log_message(self, *a):
            pass

    class Hop(End):
        def do_GET(self):
            if self.path == "/end":
                return super().do_GET()
            self.send_response(302)
            self.send_header("Location", self.server.target)
            self.end_headers()

        do_POST = do_GET

    other = start(HTTPServer(("127.0.0.1", 0), End))
    hop = HTTPServer(("127.0.0.1", 0), Hop)
    port = start(hop)
    hop.target = f"http://localhost:{other}/end"
    return hop, f"http://127.0.0.1:{port}/", got


def test_credentials_do_not_follow_a_redirect_to_another_server(redirect):
    hop, url, got = redirect
    with pytest.raises(urllib.error.HTTPError) as refused:
        jira._http("GET", url, "SECRET")
    refused.value.close()
    with pytest.raises(urllib.error.HTTPError) as refused:
        _http_post(url, {}, "KEY", 5)
    refused.value.close()
    assert got == []
    assert auth._get_json(url, 5) == {"ok": 1}  # nothing secret in it
    hop.target = "/end"
    assert jira._http("GET", url, "SECRET") == {"ok": 1}
    assert got == [None, "Basic SECRET"]


@pytest.mark.parametrize(
    "secret",
    [
        "gsk_" + "a1" * 26,
        "xoxb-" + "1234567890-abcdefghij",
        "AIza" + "B2" * 17 + "c",
        "glpat-" + "a1" * 10,
        "fm_a1b2c3d4e5f6." + "Zz9" * 14,
    ],
)
def test_bare_tokens_are_redacted(secret):
    assert redact_secrets(f"log {secret} end") == "log [REDACTED] end"


def test_an_unprotected_token_file_is_reported(tmp_path, monkeypatch, caplog):
    def fail(*a, **kw):
        raise OSError("no such program")

    monkeypatch.setattr("subprocess.run", fail)
    monkeypatch.setattr("pathlib.Path.chmod", fail)
    cfg = config.Config(mcp_token_path=str(tmp_path / "mcp_token"))
    with caplog.at_level(logging.WARNING):
        token = cfg.get_or_create_mcp_token()
    assert "mcp_token" in caplog.text and token not in caplog.text


def test_helper_programs_have_a_timeout(monkeypatch):
    seen = []

    def run(cmd, **kw):
        seen.append(kw.get("timeout"))
        raise mcp_serve.subprocess.TimeoutExpired(cmd, kw.get("timeout") or 0)

    monkeypatch.setattr("subprocess.run", run)
    assert common._copy_to_clipboard("x") is False
    if mcp_serve.os.name == "nt":
        assert mcp_serve.cmd_mcp_uninstall_startup(Namespace()) == 1
    assert seen and all(seen)


def test_a_public_name_with_a_private_address_is_refused(monkeypatch):
    def resolve(host, *a, **kw):
        if host == "gone.example":
            raise socket.gaierror
        ip = {"inside.example": "10.0.0.5", "mixed.example": "::1"}.get(host, "93.184.216.34")
        return [(0, 0, 0, "", ("93.184.216.34", 0)), (0, 0, 0, "", (ip, 0))]

    monkeypatch.setattr(browser.socket, "getaddrinfo", resolve)
    for host in ("inside.example", "mixed.example"):
        with pytest.raises(ValueError, match="blocked"):
            browser._assert_safe_browse_url(f"https://{host}/")
    browser._assert_safe_browse_url("https://fine.example/")
    browser._assert_safe_browse_url("https://gone.example/")  # the browser reports this itself


# --- the model gateway --------------------------------------------------------------------------


def gateway(store, reply, sent, model="m1"):
    def post(url, body, key, timeout):
        sent.append(body)
        return {"choices": [reply]}

    return Gateway(store, [Provider("x", "http://x", "NOKEY", model, key_optional=True)], post=post)


ASK = [{"role": "user", "content": "q"}]


def test_a_cut_off_answer_says_so_and_is_not_cached(store):
    sent = []
    gw = gateway(store, {"finish_reason": "length", "message": {"content": "half an"}}, sent)
    assert gw.complete(ASK)["content"].startswith("half an\n\n[cut")
    gw.complete(ASK)
    assert len(sent) == 2 and sent[0]["max_tokens"] == 8192


def test_the_output_limit_can_be_changed_or_left_out(store, monkeypatch):
    sent = []
    reply = {"finish_reason": "stop", "message": {"content": "a"}}
    for value in ("500", "0"):
        monkeypatch.setenv("FOREMAN_MAX_TOKENS", value)
        gateway(store, reply, sent).complete(ASK, use_cache=False)
    assert sent[0]["max_tokens"] == 500 and "max_tokens" not in sent[1]


def test_another_model_does_not_get_the_cached_answer(store):
    sent = []
    reply = {"finish_reason": "stop", "message": {"content": "a"}}
    for model in ("m1", "m1", "m2"):
        gateway(store, reply, sent, model).complete(ASK)
    assert [b["model"] for b in sent] == ["m1", "m2"]


# --- limits and speed ---------------------------------------------------------------------------


def test_a_huge_diff_keeps_its_file_list_short():
    diff = "".join(
        f"diff --git a/src/f{i}.py b/src/f{i}.py\n--- a/src/f{i}.py\n+++ b/src/f{i}.py\n"
        "@@ -1 +1 @@\n-a\n+b\n"
        for i in range(5000)
    )
    out = shape_diff(diff)
    assert out.startswith("5000 files changed, +5000 -5000")
    assert "and 4800 more files" in out and len(out) < 30_000


def test_git_log_has_a_limit():
    asked = []

    def run(cmd, **kw):
        asked.append(cmd[4])
        return Namespace(returncode=0, stdout="", stderr="")

    log = {t.name: t for t in GitConnector(["/r/app"], run=run).tools()}["git_log"]
    for n in (5, 10**9, 0):
        log.fn(repo="app", n=n)
    assert asked == ["-5", "-200", "-1"]


def test_memory_k_is_clamped(store):
    mem = Memory(store.db)
    for i in range(80):
        mem._upsert("kb", f"n{i}.md", [("t", f"zebra {i}")], 1.0)
    assert [len(mem.search("zebra", k)) for k in (6, 0, -1)] == [6, 1, 1]


def test_index_runs_reads_only_new_answers(store):
    rt = Runtime(store.db)
    for i in range(3):
        finished(rt, f"zebra {i}")
    mem = Memory(store.db)
    assert mem.index_runs() == 3
    finished(rt, "zebra new")
    seen = []
    store.db.set_trace_callback(seen.append)
    assert mem.index_runs() == 1
    store.db.set_trace_callback(None)
    assert sum("SELECT agent, input, output" in s for s in seen) == 1


def test_large_vector_search_agrees_with_the_exact_one(store, monkeypatch):
    rng = random.Random(7)
    topics = [[rng.gauss(0, 1) for _ in range(256)] for _ in range(30)]

    def near(i):
        return [x + rng.gauss(0, 0.6) for x in topics[i % 30]]

    vectors = {f"t{i}": near(i) for i in range(1500)}
    mem = Memory(store.db, lambda texts: [vectors[t.split("\n")[-1]] for t in texts])
    for i in range(0, 1500, 50):
        mem._upsert("kb", f"n{i}.md", [("t", f"t{j}") for j in range(i, i + 50)], 1.0)
    mem.embed = lambda texts: [topics[3]]
    exact = mem._vector("q", 20)
    store.db.execute("UPDATE mem_chunks SET sig=NULL WHERE id % 2 = 0")  # an older version's rows
    monkeypatch.setattr(memory, "EXACT_LIMIT", 100)
    fast = mem._vector("q", 20)
    assert len(exact) == 20 and len(set(fast) & set(exact)) >= 19
    assert store.db.execute("SELECT COUNT(*) FROM mem_chunks WHERE sig IS NULL").fetchone()[0] == 0


def test_embeddings_can_come_from_a_local_server(monkeypatch):
    calls = []
    monkeypatch.setattr(
        memory, "_embed_http", lambda base, key, model, texts: calls.append((base, key, model))
    )
    monkeypatch.setenv("FOREMAN_EMBED_BASE_URL", "http://localhost:11434/v1/")
    monkeypatch.setenv("FOREMAN_EMBED_MODEL", "nomic-embed-text")
    monkeypatch.setenv("OPENAI_API_KEY", "for-openai-only")
    memory.default_embedder()(["x"])
    assert calls == [("http://localhost:11434/v1", "", "nomic-embed-text")]


def test_an_existing_database_gets_the_new_indexes(tmp_path):
    path = tmp_path / "old.db"
    with Store(path) as s:
        Runtime(s.db)
        s.db.execute("DROP INDEX run_owners_owner")
        s.db.execute("DROP INDEX runs2_updated")
        s.db.commit()
    with Store(path) as s:
        Runtime(s.db)
        names = {r[0] for r in s.db.execute("SELECT name FROM sqlite_master WHERE type='index'")}
    assert {"run_owners_owner", "runs2_updated", "runs2_created", "llm_calls_ts"} <= names


def test_a_users_page_still_notices_every_change(tmp_path):
    app = App(tmp_path / "f.db", tmp_path)
    seen = []
    with app.connect() as c:
        rt = Runtime(c, clock=lambda: time.time() + len(seen))
        rid = rt.create("x", "y", owner="bob")

        def body(ctx):
            seen.append(app.version("bob"))
            ctx.step("llm", "a", {}, lambda: seen.append(app.version("bob")))
            seen.append(app.version("bob"))
            return "done"

        rt.execute(rid, body)
        seen.append(app.version("bob"))
    assert len(set(seen)) == 4
    assert app.version("carol") == app.version("dave")
