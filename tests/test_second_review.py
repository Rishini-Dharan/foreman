"""Findings of the second self-review (December 2026)."""

import argparse
import io
import json
import sqlite3
import threading
import urllib.error
import urllib.request
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from foreman import agent, auth, config, fetch, policy
from foreman.connectors.jira import JiraConnector
from foreman.errors import BadFile
from foreman.events import Tool
from foreman.gateway import Gateway, NoProviderError, Provider
from foreman.maintenance import prune
from foreman.mcp_server import Server, serve_http
from foreman.memory import Memory
from foreman.runtime import Runtime
from foreman.store import Store


def _ping(port, token):
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}/mcp",
        data=b'{"jsonrpc":"2.0","id":1,"method":"ping"}',
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            return resp.status
    except urllib.error.HTTPError as e:
        e.close()
        return e.code


# --- 1. user tokens on the MCP server ------------------------------------------------


def test_a_database_error_while_checking_a_token_gets_an_answer(tmp_path):
    class Broken:
        def token_lookup(self, token):
            raise sqlite3.OperationalError("database is locked")

    with Store(tmp_path / "a.db") as store:
        httpd = serve_http(Server([], Runtime(store.db), policy.Policy()), port=0, auth=Broken())
        try:
            assert _ping(httpd.server_address[1], "fm_x.y") == 503
        finally:
            httpd.shutdown()
            httpd.server_close()


def test_the_token_check_does_not_depend_on_one_connection(tmp_path):
    cfg = config.Config(db_url=str(tmp_path / "a.db"))
    with Store(cfg.db_target) as store:
        auth.AuthStore.ensure_schema(store.db)
        token = auth.AuthStore(store.db).token_create("alice", "ci")[0]
        checker = auth.token_store(cfg)
    # the connection it was made with is closed now, as after a database restart
    assert checker.token_lookup(token)["sub"] == "alice"


# --- 2. prune keeps answers with their owner -----------------------------------------


def _answers(mem, owner):
    return [h.ref for h in mem.search("zebra", owner=owner)]


def test_prune_leaves_answers_with_their_owner():
    with Store(":memory:") as store:
        rt = Runtime(store.db, clock=lambda: 1000.0)
        hers, mine = rt.create("ask", "q", owner="alice"), rt.create("ask", "q")
        rt.execute(hers, lambda ctx: "zebra one")
        rt.execute(mine, lambda ctx: "zebra two")
        gone = rt.create("ask", "q", owner="alice")
        rt.execute(gone, lambda ctx: "not indexed")
        mem = Memory(store.db, operator="boss")
        mem.index_runs()
        store.db.execute("DELETE FROM mem_chunks WHERE ref=?", (f"run:{gone}",))
        store.db.commit()
        for _ in range(2):  # a second prune must not drop the owners either
            assert prune(store.db, 1)["runs"] in (3, 0)
            assert _answers(mem, "alice") == [f"run:{hers}"]
            assert _answers(mem, "boss") == [f"run:{mine}"]
            assert _answers(mem, "bob") == []
            assert len(_answers(mem, None)) == 2
        assert rt.owner(gone) is None  # nothing refers to it any more


def test_an_answer_whose_owner_was_lost_is_not_the_operators():
    """Older versions pruned the owner and kept the answer."""
    with Store(":memory:") as store:
        rt = Runtime(store.db)
        rid = rt.create("ask", "q", owner="alice")
        rt.execute(rid, lambda ctx: "zebra one")
        mem = Memory(store.db, operator="boss")
        mem.index_runs()
        for table, column in (("runs2", "id"), ("run_owners", "run_id")):
            store.db.execute(f"DELETE FROM {table} WHERE {column}=?", (rid,))
        store.db.commit()
        assert _answers(mem, "boss") == [] and len(_answers(mem, None)) == 1


# --- 3 and 8. config.toml values -----------------------------------------------------


def _load(tmp_path, text):
    path = tmp_path / "config.toml"
    path.write_text(text, encoding="utf-8")
    return config.load(path)


def test_an_unquoted_standup_time_works(tmp_path):
    assert _load(tmp_path, "standup_at = 09:30:00").standup_at == "09:30"
    assert _load(tmp_path, 'standup_at = "9:05"').standup_at == "9:05"


@pytest.mark.parametrize(
    "line",
    [
        'standup_at = "9"',
        'standup_at = "25:00"',
        'standup_at = "soon"',
        'github = "false"',
        'max_steps = "8"',
        "max_steps = true",
        "max_steps = 2.5",
        'review_wait_hours = "4"',
        "author = 5",
    ],
)
def test_a_value_of_the_wrong_kind_is_an_error_that_names_the_setting(tmp_path, line):
    with pytest.raises(BadFile, match=line.split()[0]):
        _load(tmp_path, line)


def test_whole_numbers_are_fine_for_hours(tmp_path):
    cfg = _load(tmp_path, "review_wait_hours = 2\nwatch_interval_minutes = 0.5\nmcp_port = 9000")
    assert (cfg.review_wait_hours, cfg.watch_interval_minutes, cfg.mcp_port) == (2, 0.5, 9000)


# --- 4 and 5. what a provider says ---------------------------------------------------


def _gateway(store, post):
    provider = Provider("p", "http://x", "NO_SUCH_KEY", "m", key_optional=True)
    return Gateway(store, [provider], post=post, sleep=lambda s: None)


def _refuse(message):
    def post(url, body, key, timeout):
        reply = io.BytesIO(json.dumps({"error": {"message": message}}).encode())
        raise urllib.error.HTTPError(url, 400, "Bad Request", {}, reply)

    return post


def test_the_providers_reason_is_shown_without_secrets():
    with Store(":memory:") as store:
        secret = "sk-" + "a1" * 15
        with pytest.raises(NoProviderError) as err:
            _gateway(store, _refuse(f"unknown model x for key {secret}")).complete([])
        assert "HTTP 400: unknown model x" in str(err.value) and secret not in str(err.value)


def test_a_model_that_refuses_max_tokens_names_the_setting():
    with Store(":memory:") as store, pytest.raises(NoProviderError, match="FOREMAN_MAX_TOKENS=0"):
        _gateway(store, _refuse("Unsupported parameter: 'max_tokens'")).complete([])


@pytest.mark.parametrize("body", [b"", b"<html>oops</html>", b"[]", b'{"error": null}'])
def test_an_unreadable_reason_is_no_problem(body):
    def post(url, *rest):
        raise urllib.error.HTTPError(url, 400, "Bad Request", {}, io.BytesIO(body))

    with Store(":memory:") as store, pytest.raises(NoProviderError, match="HTTP 400"):
        _gateway(store, post).complete([])


def _replies(*messages, finish="stop"):
    left = list(messages)
    return lambda *a: {"choices": [{"message": left.pop(0), "finish_reason": finish}]}


def test_an_empty_reply_is_asked_again():
    with Store(":memory:") as store:
        gw = _gateway(store, _replies({"content": None}, {"content": "  "}, {"content": "hi"}))
        assert gw.complete([])["content"] == "hi"


def test_a_run_with_only_empty_replies_is_not_done():
    with Store(":memory:") as store:
        res = agent.run("q", [], _gateway(store, _replies(*[{"content": ""}] * 3)), store)
        assert res.status == "failed" and "empty" in res.answer


def test_a_refusal_is_an_answer():
    with Store(":memory:") as store:
        gw = _gateway(store, _replies({"content": None, "refusal": "I can't help with that."}))
        assert gw.complete([])["content"] == "I can't help with that."


# --- 6. an MCP request does not count the whole index --------------------------------


def test_counting_the_memory_index_does_not_read_the_vectors():
    with Store(":memory:") as store:
        mem = Memory(store.db, embed=lambda texts: [[1.0, -1.0]] * len(texts))
        mem._upsert("kb", "a.md", [("t", "zebra"), ("t", "lion")], 1.0)
        mem.embed = None
        mem._upsert("kb", "b.md", [("t", "tiger")], 1.0)
        store.db.execute("UPDATE mem_chunks SET sig=NULL WHERE text='lion'")  # an older version
        seen = []
        store.db.set_trace_callback(seen.append)
        stats = mem.stats()
        store.db.set_trace_callback(None)
        assert (stats["chunks"], stats["with_vectors"], stats["documents"]) == (3, 2, 2)
        for sql in seen:
            plan = " ".join(row[3] for row in store.db.execute(f"EXPLAIN QUERY PLAN {sql}"))
            assert "INDEX" in plan, (sql, plan)


# --- 9. arguments that are not an object ---------------------------------------------


class _Script:
    def __init__(self, *messages):
        self.left, self.seen = list(messages), []

    def complete(self, messages, **kw):
        self.seen.append([dict(m) for m in messages])
        return self.left.pop(0)


def _call(name, arguments, cid="1"):
    return {"tool_calls": [{"id": cid, "function": {"name": name, "arguments": arguments}}]}


@pytest.mark.parametrize("egress", [None, "url"])
def test_a_list_as_arguments_is_an_error_the_model_can_correct(egress):
    ran = []
    tool = Tool("look", "d", {}, lambda url="": ran.append(url) or "page", egress=egress)
    with Store(":memory:") as store:
        llm = _Script(_call("look", "[1]"), {"content": "recovered"})
        res = agent.run("q", [tool], llm, store)
        assert (res.status, res.answer, ran) == ("done", "recovered", [])
        assert "invalid tool-call arguments" in res.trace[0]["output"]


def test_arguments_that_are_already_an_object_are_used():
    tool = Tool("look", "d", {}, lambda x: f"got {x}")
    with Store(":memory:") as store:
        res = agent.run("q", [tool], _Script(_call("look", {"x": 1}), {"content": "ok"}), store)
        assert res.status == "done" and res.trace[0]["output"] == "got 1"


def test_mcp_refuses_arguments_that_are_not_an_object():
    with Store(":memory:") as store:
        tool = Tool("look", "d", {}, lambda url: "page", egress="url")
        srv = Server([tool], Runtime(store.db), policy.Policy())
        call = {"name": "look", "arguments": [1]}
        reply = srv.handle({"id": 1, "method": "tools/call", "params": call})
        assert reply["error"]["code"] == -32602 and not Runtime(store.db).list()


# --- 10. the operator's own calls ----------------------------------------------------


def test_a_token_without_a_name_belongs_to_the_configured_owner(tmp_path, monkeypatch, capsys):
    from foreman import cli

    monkeypatch.setenv("FOREMAN_HOME", str(tmp_path))
    assert cli.main(["token", "create", "--name", "a"]) == 0
    (tmp_path / "config.toml").write_text('owner = "boss"\n', encoding="utf-8")
    assert cli.main(["token", "create", "--name", "b"]) == 0
    assert cli.main(["token", "create", "--name", "c", "--sub", "alice"]) == 0
    out = capsys.readouterr().out
    assert "for local " in out and "for boss " in out and "for alice " in out


def test_the_proxy_dashboard_knows_the_operator(tmp_path, monkeypatch):
    from foreman.commands import serve

    monkeypatch.setenv("FOREMAN_HOME", str(tmp_path))
    (tmp_path / "config.toml").write_text('owner = "boss"\n', encoding="utf-8")
    (tmp_path / "policy.toml").write_text('[user_tools]\n"*" = "deny"\n', encoding="utf-8")
    used = []

    class Proxy:
        def __init__(self, downstream, rt, rules, **kw):
            used.append(rules)

        def serve(self):
            pass

        stop_watcher = serve

    class Client:
        def __init__(self, *a, **kw):
            pass

        def start(self):
            pass

        close = start

    monkeypatch.setattr("foreman.mcp_proxy.ProxyServer", Proxy)
    monkeypatch.setattr("foreman.mcp_proxy.StdioMCPClient", Client)
    try:
        assert serve.cmd_proxy(argparse.Namespace(downstream=["x"], policy=None)) == 0
    finally:
        while serve._OPEN:
            serve._OPEN.pop().close()
    tool = Tool("git_log", "d", {}, lambda: "")
    assert used[0].for_owner("boss").decide(tool) == policy.ALLOW
    assert used[0].for_owner("alice").decide(tool) == policy.DENY


# --- 11 and 12. where requests may go ------------------------------------------------


def test_a_redirect_to_another_kind_of_address_is_refused():
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(302)
            self.send_header("Location", "ftp://127.0.0.1:1/x")
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *a):
            pass

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    try:
        with pytest.raises(urllib.error.HTTPError, match="refused") as err:
            fetch.send(f"http://127.0.0.1:{httpd.server_address[1]}/", timeout=5)
        err.value.close()
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_a_jira_comment_goes_to_an_issue_and_nowhere_else():
    sent = []
    env = {"JIRA_BASE_URL": "https://j", "JIRA_EMAIL": "e", "JIRA_API_TOKEN": "t"}
    jira = JiraConnector("", http=lambda m, url, *a: sent.append(url) or {}, env=env)
    comment = next(t for t in jira.tools() if t.name == "jira_comment").fn
    for key in ("../project/X?a=", "ABC-1/../../x", "ABC-1?x", "ABC", "", "ABC-1\n"):
        with pytest.raises(ValueError, match="issue key"):
            comment(key=key, body="hi")
    assert not sent
    comment(key="ABC_2-17", body="hi")
    assert sent == ["https://j/rest/api/3/issue/ABC_2-17/comment"]


# --- 13. one approval among many -----------------------------------------------------


def test_finding_the_approval_of_a_run_reads_only_that_one():
    with Store(":memory:") as store:
        rt = Runtime(store.db)
        parent = rt.create("plan", "p")
        child = rt.create("ask", "q", rid=f"{parent}.0")
        other = rt.create("ask", "q")
        for rid in (other, child):
            rt.execute(rid, lambda ctx, rid=rid: str(ctx.approval("t", {"rid": rid})))
        ids = {row[1]: row[0] for row in rt.pending_approvals()}
        assert rt.pending_for(parent) == (ids[child], "t") == rt.pending_for(child)
        assert rt.pending_for(other) == (ids[other], "t")
        rt.decide(ids[other], True)
        assert rt.pending_for(other) is None


# --- 14. a long conversation still fits ----------------------------------------------


def test_old_tool_results_are_shortened_for_the_model_and_replay_is_unchanged(monkeypatch):
    monkeypatch.setenv("FOREMAN_MAX_CONTEXT_CHARS", "30000")
    tool = Tool("look", "d", {}, lambda n: f"start-{n} " + "x" * 12000)
    calls = [_call("look", json.dumps({"n": n}), str(n)) for n in range(5)]
    with Store(":memory:") as store:
        llm = _Script(*calls, {"content": "done"})
        res = agent.run("q", [tool], llm, store, max_steps=6)
        assert res.answer == "done"
        for sent in llm.seen:
            assert sum(len(m["content"]) for m in sent) <= 30000
        last = [m["content"] for m in llm.seen[-1] if m["role"] == "tool"]
        assert "shortened" in last[0] and "start-0" in last[0]
        assert last[0].endswith("</tool_output>")
        assert "shortened" not in last[-1] and len(last[-1]) > 12000
        # the journal does not depend on the limit: the same run replays under another one
        store.db.execute("UPDATE runs2 SET status='failed' WHERE id=?", (res.run_id,))
        store.db.execute("DELETE FROM steps WHERE seq=(SELECT MAX(seq) FROM steps)")
        store.db.commit()
        monkeypatch.setenv("FOREMAN_MAX_CONTEXT_CHARS", "1000000")
        again = agent.resume(res.run_id, [tool], _Script({"content": "resumed"}), store)
        assert again.answer == "resumed"


# --- 15. the containers get every setting --------------------------------------------


def test_compose_passes_the_documented_settings():
    from pathlib import Path

    text = (Path(__file__).parent.parent / "docker-compose.yml").read_text(encoding="utf-8")
    for name in (
        "FOREMAN_LLM_BASE_URL",
        "FOREMAN_LLM_MODEL",
        "FOREMAN_MAX_TOKENS",
        "FOREMAN_EMBED_BASE_URL",
        "FOREMAN_OIDC_ISSUER",
        "FOREMAN_OIDC_CLIENT_ID",
        "FOREMAN_OIDC_CLIENT_SECRET",
        "FOREMAN_OIDC_REDIRECT_URI",
        "FOREMAN_OIDC_ALLOWED",
        "FOREMAN_ALLOWED_HOSTS",
    ):
        assert f"- {name}\n" in text, name


def test_watch_sends_alerts_with_an_unquoted_time(tmp_path):
    from foreman import proactive
    from foreman.events import Event

    cfg = _load(tmp_path, "standup_at = 09:30:00")
    now, sent = datetime.now().astimezone(), []
    with Store(":memory:") as store:
        red = Event("github", "ci_failed", "red build", now, url="u")
        proactive.tick([red], now, cfg, store, lambda: "s", lambda a: sent.append(a.title) or True)
    assert "CI failing: red build" in sent
