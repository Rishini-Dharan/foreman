"""Findings of the third self-review (December 2026)."""

import argparse
import json
import re
import socket
import sqlite3
import subprocess
import threading
import time
from datetime import datetime, timedelta
from email.message import Message
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from foreman import agent, auth, config, dashboard, evals, mcp_proxy, policy, proactive
from foreman.cli import main
from foreman.commands import common, run
from foreman.connectors import gather
from foreman.connectors.git import GitConnector
from foreman.connectors.github import GitHubConnector
from foreman.connectors.jira import JiraConnector
from foreman.connectors.kb import KBConnector
from foreman.errors import UserError
from foreman.events import Tool
from foreman.gateway import Gateway, NoProviderError, Provider
from foreman.mcp_server import Server, serve_http
from foreman.memory import Memory
from foreman.redact import redact_secrets
from foreman.runtime import Runtime
from foreman.store import Store


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("FOREMAN_HOME", str(tmp_path))
    return tmp_path


# --- 1. a redirected POST is not a success ---


@pytest.fixture
def moved():
    """A server whose /<code>/... addresses redirect to /new."""
    hits = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            hits.append((self.command, self.path))
            code = self.path.split("/")[1]
            self.send_response(int(code) if code.isdigit() else 200)
            if code.isdigit():
                self.send_header("Location", "/new")
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"{}")

        do_POST = do_GET

        def log_message(self, *a):
            pass

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_address[1]}", hits
    srv.shutdown()
    srv.server_close()


def _jira(url):
    env = {"JIRA_BASE_URL": url, "JIRA_EMAIL": "a", "JIRA_API_TOKEN": "b"}
    return JiraConnector("", env=env)


@pytest.mark.parametrize("code", [301, 302])
def test_a_comment_that_was_redirected_is_not_reported_as_posted(moved, code):
    url, hits = moved
    with pytest.raises(OSError, match="moved") as refused:
        _jira(f"{url}/{code}")._comment("ABC-1", "hi")
    refused.value.close()
    assert [method for method, _ in hits] == ["POST"]


def test_an_alert_that_was_redirected_is_not_reported_as_sent(moved, capsys):
    url, _ = moved
    assert proactive.notify_webhook(proactive.Alert("k", "t"), f"{url}/302/SECRET") is False
    out = capsys.readouterr().out
    assert "302" in out and "SECRET" not in out


def test_see_other_after_a_post_is_followed(moved):
    # 303 means: done, the answer is over there
    url, hits = moved
    assert proactive.notify_webhook(proactive.Alert("k", "t"), f"{url}/303") is True
    assert hits == [("POST", "/303"), ("GET", "/new")]


# --- 2. output that is not UTF-8 ---------------------------------------------------------


def test_a_diff_that_is_not_utf8_is_still_a_diff(tmp_path):
    repo = tmp_path / "app"
    repo.mkdir()

    def git(*args):
        who = ["-c", "user.name=a", "-c", "user.email=a@example.com"]
        subprocess.run(["git", "-C", str(repo), *who, *args], capture_output=True, check=True)

    git("init", "-q")
    (repo / "a.txt").write_bytes(b"one\n")
    git("add", ".")
    git("commit", "-qm", "x")
    (repo / "a.txt").write_bytes("caf\xe9\n".encode("latin-1"))
    diff = next(t for t in GitConnector([str(repo)]).tools() if t.name == "git_diff")
    out = diff.fn(repo="app")
    assert "1 files changed" in out and "+caf" in out


def test_gh_output_that_is_not_utf8_is_read():
    seen = {}

    def fake(cmd, **kw):
        seen.update(kw)
        return subprocess.CompletedProcess(cmd, 0, "ok", "")

    GitHubConnector(run=fake)._gh("pr", "diff", "u")
    assert seen["errors"] == "replace"


@pytest.mark.parametrize("make", [lambda r: GitConnector(["r"], run=r), GitHubConnector])
def test_missing_output_is_an_error_and_not_the_word_none(make):
    connector = make(lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, None, ""))
    with pytest.raises(RuntimeError, match="no output"):
        connector._gh("pr") if connector.name == "github" else connector._git("r", "diff")


# --- 4. a worker that cannot start a run ---


def _queued(home):
    store = Store(home / "foreman.db")
    rt = Runtime(store.db)
    rid = rt.create("ask", "q", queued=True)
    rt.enqueue(rid)
    return store, rt, rid


def _work():
    assert run.cmd_worker(argparse.Namespace(concurrency=1, once=True, poll=0.05)) == 0


def test_a_run_stays_queued_when_the_database_is_busy(home, monkeypatch):
    def busy(*a):
        raise sqlite3.OperationalError("database is locked")

    store, rt, rid = _queued(home)
    with store:
        monkeypatch.setattr(run, "_tools", busy)
        _work()
        assert rt.get(rid).status == "queued" and rt.queue_depth() == 1
        # its claim runs out and the next worker takes it
        assert rt.claim_next("other", timeout=-1) == rid


def test_a_run_whose_tools_cannot_be_built_fails_visibly(home, monkeypatch):
    def broken(*a):
        raise ValueError("bad setting")

    store, rt, rid = _queued(home)
    with store:
        monkeypatch.setattr(run, "_tools", broken)
        _work()
        found = rt.get(rid)
        assert found.status == "failed" and "bad setting" in found.error
        assert rt.queue_depth() == 0


# --- 5. redaction ---


@pytest.mark.parametrize(
    "text",
    [
        '{"access_token": "%s"}',
        "client_secret=%s",
        "JIRA_API_TOKEN=%s",
        "AWS_SECRET_ACCESS_KEY=%s",
        "Authorization: Basic %s",
        '{"Authorization": "Basic %s"}',
    ],
)
def test_secrets_with_longer_names_are_redacted(text):
    out = redact_secrets(text % "VALUE0123456789")
    assert "VALUE" not in out and "[REDACTED]" in out
    if text.startswith("{"):
        json.loads(out)


def test_settings_that_are_no_secrets_stay_readable():
    text = "FOREMAN_MAX_TOKENS=0 and prompt_tokens: 12"
    assert redact_secrets(text) == text


# --- 6. the judge ---


def test_the_judge_can_grade_a_plan():
    seen = []

    class Judge:
        def complete(self, messages, **kw):
            seen.append(messages)
            if messages[0]["content"] == evals.JUDGE:
                return {"content": '{"faithful": 5, "useful": 5, "concise": 5}'}
            return {"content": '{"steps": [{"agent": "researcher", "task": "x"}]}'}

    case = {"name": "p", "agent": "plan", "goal": "What did we decide?", "checks": {}}
    graded = evals.run_suite([case], Judge(), use_judge=True)["cases"][0]
    assert graded["passed"], graded["error"]
    assert graded["metrics"]["judge"]["faithful"] == 5
    assert "What did we decide?" in seen[-1][1]["content"]
    assert "researcher" in seen[-1][1]["content"]


# --- 7. one server per port ---


def test_a_second_dashboard_on_the_same_port_is_refused(tmp_path):
    app = dashboard.App(tmp_path / "f.db", tmp_path)
    first = dashboard.serve(app, 0)
    try:
        with pytest.raises(UserError, match="in use"):
            dashboard.serve(app, first.server_address[1])
    finally:
        first.server_close()


def test_a_second_mcp_server_on_the_same_port_is_refused():
    with Store() as store:
        server = Server([], Runtime(store.db), policy.Policy())
        first = serve_http(server, port=0)
        try:
            with pytest.raises(UserError, match="in use"):
                serve_http(server, port=first.server_address[1])
        finally:
            first.shutdown()
            first.server_close()


# --- 8. tokens while the database is locked ---


def test_a_valid_token_works_while_another_process_writes(tmp_path):
    with Store(tmp_path / "f.db") as store:
        auth.AuthStore.ensure_schema(store.db)
        store.db.execute("PRAGMA journal_mode=WAL")
        users = auth.AuthStore(store.db)
        token, _ = users.token_create("al", "ci")
        other = sqlite3.connect(tmp_path / "f.db", isolation_level=None)
        other.execute("BEGIN IMMEDIATE")
        try:
            started = time.monotonic()
            assert users.token_lookup(token)["sub"] == "al"
            assert time.monotonic() - started < 3  # the usual wait for the lock is 5 s
        finally:
            other.rollback()
            other.close()
        assert store.db.execute("PRAGMA busy_timeout").fetchone()[0] == 5000


def test_the_last_use_of_a_token_is_written_once_a_minute(tmp_path):
    now = [1000.0]
    with Store(tmp_path / "f.db") as store:
        auth.AuthStore.ensure_schema(store.db)
        users = auth.AuthStore(store.db, clock=lambda: now[0])
        token, rec = users.token_create("al", "ci")
        stamps = []
        for now[0] in (1000.0, 1030.0, 1070.0):
            assert users.token_lookup(token)
            stamps.append(users.token_list()[0]["last_used"])
        assert stamps == [1000.0, 1000.0, 1070.0]
        users.token_revoke(rec["id"])
        assert users.token_lookup(token) is None


# --- 9. sign-in turned off ---


def test_sessions_end_when_sign_in_is_turned_off(home, monkeypatch):
    cfg = config.load()
    monkeypatch.setenv("FOREMAN_OIDC_ISSUER", "http://i")
    monkeypatch.setenv("FOREMAN_OIDC_CLIENT_ID", "c")
    monkeypatch.setenv("FOREMAN_OIDC_ALLOWED", "*")
    kinds = []
    for turned_on in (True, False):
        if not turned_on:
            for name in ("ISSUER", "CLIENT_ID", "ALLOWED"):
                monkeypatch.delenv(f"FOREMAN_OIDC_{name}")
        app, httpd, _ = common._start_dashboard(cfg, lambda rid: None, bind="127.0.0.1", port=0)
        httpd.server_close()
        if turned_on:
            with app.connect() as c:
                users = auth.AuthStore(c)
                users.upsert_user("u1", "u1@x.com", email_verified=True)
                sid = users.session_create("u1")[0]
        headers = Message()
        headers["Cookie"] = f"{auth.SESSION_COOKIE}={sid}"
        kinds.append((app.principal(headers, {}) or {}).get("kind"))
    assert kinds == ["session", None]


# --- 10. the context limit ---


def _asks(name, args, call_id="c1"):
    call = {"id": call_id, "type": "function", "function": {"name": name, "arguments": args}}
    return {"tool_calls": [call]}


class _Model:
    def __init__(self, *replies):
        self.replies, self.seen = list(replies), []

    def complete(self, messages, **kw):
        self.seen.append(json.loads(json.dumps(messages)))
        return self.replies.pop(0)


def test_long_tool_arguments_count_towards_the_context_limit(monkeypatch):
    monkeypatch.setenv("FOREMAN_MAX_CONTEXT_CHARS", "30000")
    save = Tool("save", "d", {}, lambda path, text: "saved")
    args = [json.dumps({"path": f"n{i}.md", "text": "x" * 20000}) for i in range(3)]
    model = _Model(*[_asks("save", a, str(i)) for i, a in enumerate(args)], {"content": "done"})
    with Store() as store:
        assert agent.run("q", [save], model, store).answer == "done"
    sent = [m for m in model.seen[-1] if m["role"] == "assistant"]
    first, last = (json.loads(m["tool_calls"][0]["function"]["arguments"]) for m in sent[::2])
    assert first["path"] == "n0.md" and "shortened" in first["text"] and len(first["text"]) < 1000
    assert last["text"] == "x" * 20000


def test_a_question_over_the_context_limit_is_refused_with_the_setting(monkeypatch):
    monkeypatch.setenv("FOREMAN_MAX_CONTEXT_CHARS", "30000")
    model = _Model({"content": "never"})
    with Store() as store:
        res = agent.run("x" * 40000, [], model, store)
        assert res.status == "failed" and "FOREMAN_MAX_CONTEXT_CHARS" in res.answer
        assert model.seen == []
        monkeypatch.setenv("FOREMAN_MAX_CONTEXT_CHARS", "0")
        assert agent.resume(res.run_id, [], _Model({"content": "ok"}), store).answer == "ok"


# --- 11. the proxy resumes every run ---


def test_a_proxy_run_that_cannot_resume_does_not_hold_up_the_others(monkeypatch):
    class Downstream:
        command = None

    with Store() as store:
        rt = Runtime(store.db)
        proxy = mcp_proxy.ProxyServer(Downstream(), rt, policy.Policy())
        spec = json.dumps({"tool": "t", "args": {}, "server": None})
        rids = [rt.create("mcp_proxy_tool", spec) for _ in range(2)]
        for rid in rids:
            rt._set(rid, mcp_proxy.ATTENTION, error=mcp_proxy.INTERRUPTED)
        seen = []

        def resume(rid):
            seen.append(rid)
            if len(seen) == 1:
                raise RuntimeError("no")

        monkeypatch.setattr(proxy, "resume_run", resume)
        assert proxy.resume_approved() == 1
        assert sorted(seen) == sorted(rids)


# --- 12. settings ---


@pytest.mark.parametrize(
    "line",
    [
        "max_steps = -1",
        "watch_interval_minutes = 0",
        "watch_interval_minutes = -5",
        "watch_interval_minutes = nan",
        "review_wait_hours = -1",
        "mcp_port = 99999",
        "mcp_port = 0",
    ],
)
def test_settings_out_of_range_are_refused(tmp_path, line):
    file = tmp_path / "config.toml"
    file.write_text(line, encoding="utf-8")
    with pytest.raises(UserError, match=line.split()[0]):
        config.load(file)


def test_the_environment_wins_for_the_mcp_port(tmp_path, monkeypatch):
    file = tmp_path / "config.toml"
    file.write_text("mcp_port = 9000", encoding="utf-8")
    monkeypatch.setenv("FOREMAN_MCP_PORT", "9001")
    assert config.load(file).mcp_port == 9001
    monkeypatch.setenv("FOREMAN_MCP_PORT", "99999")
    with pytest.raises(UserError, match="FOREMAN_MCP_PORT"):
        config.load(file)


def test_an_empty_home_setting_counts_as_not_set(monkeypatch):
    monkeypatch.setenv("FOREMAN_HOME", "")
    assert config.home() == Path.home() / ".foreman"


# --- 13. wrong arguments of Foreman's own tools ---


@pytest.mark.parametrize(
    ("name", "args"),
    [
        ("foreman_standup", {"days": "abc"}),
        ("foreman_standup", {"days": 1e12}),
        ("foreman_standup", {"days": -1}),
        ("foreman_approvals", {"limit": "x"}),
        ("foreman_approvals", ["x"]),
        ("foreman_run_result", ["x"]),
    ],
)
def test_wrong_arguments_are_the_callers_error(name, args):
    with Store() as store:
        rt = Runtime(store.db)
        extra = common._make_mcp_extra_tools(config.Config(), rt, None, [], store)
        call = {"id": 1, "method": "tools/call", "params": {"name": name, "arguments": args}}
        reply = Server([], rt, policy.Policy(), extra).handle(call)
        assert reply["error"]["code"] == -32602


# --- 14. incomplete tool calls ---


def test_a_tool_call_without_an_id_is_answered():
    calls = [{"function": {"name": "look", "arguments": "{}"}}, {"id": "b"}]
    model = _Model({"tool_calls": calls}, {"content": "done"})
    with Store() as store:
        res = agent.run("q", [Tool("look", "d", {}, lambda: "seen")], model, store)
    assert res.answer == "done"
    asked, *answers = model.seen[1][2:]
    ids = [c["id"] for c in asked["tool_calls"]]
    assert len(set(ids)) == 2 and ids == [m["tool_call_id"] for m in answers]
    assert "seen" in answers[0]["content"] and "no tool named" in answers[1]["content"]


# --- 15. the command line ---


@pytest.mark.parametrize(
    "argv",
    [
        ["eval", "--record", "--repeat", "0"],
        ["token", "create", "--name", "n", "--expires-days", "-1"],
        ["token", "create", "--name", "n", "--expires-days", "nan"],
        ["standup", "--days", "-1"],
    ],
)
def test_impossible_numbers_are_refused(home, argv, capsys):
    with pytest.raises(SystemExit):
        main(argv)
    assert "must be" in capsys.readouterr().err


def test_a_missing_proxy_command_is_one_line(home, capfd):
    assert main(["proxy", "--", "no-such-command-xyz"]) == 1
    assert "no-such-command-xyz" in capfd.readouterr().err


def test_the_wrapped_server_stops_when_the_dashboard_port_is_taken(home, monkeypatch, capsys):
    stopped = []
    monkeypatch.setattr(mcp_proxy.StdioMCPClient, "start", lambda self: None)
    monkeypatch.setattr(mcp_proxy.StdioMCPClient, "close", lambda self: stopped.append(1))
    with socket.socket() as taken:
        taken.bind(("127.0.0.1", 0))
        taken.listen()
        port = str(taken.getsockname()[1])
        assert main(["proxy", "--dashboard", "--port", port, "--", "x"]) == 1
    assert "in use" in capsys.readouterr().err and stopped


# --- 16. a folder with the name of a note ---


def test_a_folder_named_like_a_note_is_skipped(tmp_path):
    (tmp_path / "dir.md").mkdir()
    (tmp_path / "note.md").write_text("hello world", encoding="utf-8")
    kb = KBConnector(str(tmp_path))
    assert "note.md" in kb.search("hello")
    assert [e.title for e in kb.collect(datetime.now().astimezone() - timedelta(1))] == ["note"]
    with Store() as store:
        Memory(store.db).index_vault(tmp_path)
        assert Memory(store.db).stats()["documents"] == 1


# --- 17. a chunk that disappears during a search ---


def test_search_survives_a_chunk_that_was_just_removed(tmp_path):
    (tmp_path / "a.md").write_text("redis timeout one", encoding="utf-8")
    (tmp_path / "b.md").write_text("redis timeout two", encoding="utf-8")
    with Store() as store:
        mem = Memory(store.db)
        mem.index_vault(tmp_path)
        assert len(mem.search("redis")) == 2

        class Racing:
            """Deletes one of the notes right before the first text is read."""

            def __getattr__(self, name):
                return getattr(store.db, name)

            def execute(self, sql, params=()):
                if sql.startswith("SELECT source, ref, title, text"):
                    store.db.execute("DELETE FROM mem_chunks WHERE ref='a.md'")
                return store.db.execute(sql, params)

        mem.db = Racing()
        assert [h.ref for h in mem.search("redis")] == ["b.md"]


# --- 18. an empty reply costs money ---


def test_the_cost_of_an_empty_reply_is_logged():
    reply = {
        "choices": [{"message": {"content": ""}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 100, "completion_tokens": 3, "cost": 0.5},
    }
    provider = Provider("p", "http://x", "K", "m", key_optional=True)
    with Store() as store:
        gateway = Gateway(store, [provider], post=lambda *a: reply, retries=0)
        with pytest.raises(NoProviderError):
            gateway.complete([{"role": "user", "content": "q"}])
        row = store.db.execute("SELECT ok, prompt_tokens, cost_usd FROM llm_calls").fetchone()
        assert row == (0, 100, 0.5)


# --- 19. protocol messages need no tools ---


def test_only_requests_about_tools_build_them(home, monkeypatch):
    built = []
    monkeypatch.setattr(common, "_tools", lambda *a: built.append(1) or [])
    open_call = common._mcp_calls(config.load(), [], policy.Policy())
    for method, times in (("initialize", 0), ("ping", 0), ("tools/list", 1)):
        with open_call() as server:
            assert "result" in server.handle({"id": 1, "method": method})
        assert len(built) == times, method


# --- 21. lists that were cut ---


def _issue(n):
    fields = {
        "summary": "s",
        "status": {"name": "Open"},
        "updated": datetime.now().astimezone().strftime("%Y-%m-%dT%H:%M:%S.000%z"),
    }
    return {"key": f"AB-{n}", "fields": fields}


def _full_jira(method, url, auth_header, body=None):
    limit = int(re.search(r"maxResults=(\d+)", url)[1])
    return {"issues": [_issue(n) for n in range(limit)]}


def test_a_standup_says_when_jira_has_more():
    env = {"JIRA_BASE_URL": "https://j", "JIRA_EMAIL": "a", "JIRA_API_TOKEN": "b"}
    jira = JiraConnector("updated >= -1d", http=_full_jira, env=env)
    events, errors = gather([jira], datetime.now().astimezone() - timedelta(1))
    assert len(events) == 100 and "first 100" in errors["jira"]
    search = next(t for t in jira.tools() if t.name == "jira_search")
    assert "first 30" in search.fn(jql="x")


def test_a_standup_says_when_github_has_more():
    def fake(cmd, **kw):
        found = []
        if "--author=@me" in cmd and "--state=open" not in cmd:
            when = datetime.now().astimezone().isoformat()
            repo = {"nameWithOwner": "a/b"}
            for n in range(int(cmd[cmd.index("--limit") + 1])):
                pr = {"title": "t", "url": f"u{n}", "state": "OPEN", "updatedAt": when}
                found.append({**pr, "createdAt": when, "repository": repo, "number": n})
        return subprocess.CompletedProcess(cmd, 0, json.dumps(found), "")

    gh = GitHubConnector(run=fake, which=lambda name: name)
    events, errors = gather([gh], datetime.now().astimezone() - timedelta(1))
    assert len(events) == 50 and "first 50" in errors["github"]


# --- 22. the proxy's dashboard ---


def test_the_proxy_dashboard_uses_its_own_connection_and_the_step_limit(home, monkeypatch):
    from foreman.commands import serve

    (home / "config.toml").write_text("max_steps = 3", encoding="utf-8")
    resumed, callbacks = [], []

    class Httpd:
        serve_forever = server_close = lambda self: None

    def fake_dashboard(cfg, on_approved, *, bind, port):
        callbacks.append(on_approved)
        return None, Httpd(), ""

    def answer(self):
        with Store(home / "foreman.db") as store:
            rid = Runtime(store.db).create("ask", "q")
        self.rt = None  # the shared connection must not be touched by the dashboard's thread
        callbacks[0](rid)

    monkeypatch.setattr(serve, "_start_dashboard", fake_dashboard)
    monkeypatch.setattr(serve.service, "resume_run", lambda *a, **kw: resumed.append(kw))
    monkeypatch.setattr(mcp_proxy.StdioMCPClient, "start", lambda self: None)
    monkeypatch.setattr(mcp_proxy.ProxyServer, "serve", answer)
    real_get, threads = Runtime.get, []
    monkeypatch.setattr(
        Runtime, "get", lambda self, rid: threads.append(id(self.db)) or real_get(self, rid)
    )
    shared = []
    real_init = mcp_proxy.ProxyServer.__init__

    def init(self, downstream, runtime, *a, **kw):
        shared.append(id(runtime.db))
        real_init(self, downstream, runtime, *a, **kw)

    monkeypatch.setattr(mcp_proxy.ProxyServer, "__init__", init)
    assert main(["proxy", "--dashboard", "--", "x"]) == 0
    assert resumed == [{"max_steps": 3}]
    assert threads and shared[0] not in threads


# --- found while testing: a short lock, and refusals that got lost ---


@pytest.mark.parametrize("status", ["needs_attention", "failed", "waiting_approval"])
def test_a_run_continues_although_the_database_was_locked_for_a_moment(tmp_path, status):
    with Store(tmp_path / "f.db") as store:
        rt = Runtime(store.db)
        rid = rt.create("x", "q")
        rt._set(rid, status, error="e")
        other = sqlite3.connect(tmp_path / "f.db", isolation_level=None, check_same_thread=False)
        other.execute("BEGIN IMMEDIATE")
        timer = threading.Timer(0.3, lambda: other.execute("COMMIT"))
        timer.start()
        ran = []
        assert rt.execute(rid, lambda ctx: ran.append(1) or "ok").status == "done"
        timer.join()
        other.close()
        assert ran == [1]


def test_a_run_that_another_process_finished_meanwhile_is_not_run_again(tmp_path, monkeypatch):
    with Store(tmp_path / "f.db") as store:
        rt = Runtime(store.db)
        rid = rt.create("x", "q")
        rt._set(rid, "failed", error="first")

        def lost_the_race(run_id, owner_id):
            rt._set(rid, "failed", error="second")  # the other process ran it and stopped
            return False

        monkeypatch.setattr(rt, "_try_acquire_lease", lost_the_race)
        found = rt.execute(rid, lambda ctx: pytest.fail("ran twice"))
        assert found.error == "second"


@pytest.mark.parametrize("kind", ["mcp", "dashboard"])
@pytest.mark.parametrize("host", ["evil.example", None])
def test_a_refusal_arrives_although_the_body_comes_late(tmp_path, kind, host):
    with Store(tmp_path / "f.db") as store:
        if kind == "mcp":
            server = Server([], Runtime(store.db), policy.Policy())
            httpd, path = serve_http(server, port=0, token="right"), "/mcp"
        else:
            httpd = dashboard.serve(dashboard.App(tmp_path / "f.db", tmp_path), 0)
            threading.Thread(target=httpd.serve_forever, daemon=True).start()
            path = "/api/approvals/1"
        port = httpd.server_address[1]
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=10) as conn:
                head = f"POST {path} HTTP/1.1\r\nHost: {host or f'127.0.0.1:{port}'}\r\n"
                conn.sendall(f"{head}Content-Length: 40\r\n\r\n".encode())
                time.sleep(0.2)
                conn.sendall(b"x" * 40)
                time.sleep(0.2)
                assert conn.recv(100).split()[1] in (b"403", b"421")
        finally:
            httpd.shutdown()
            httpd.server_close()
