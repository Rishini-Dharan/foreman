"""Regression tests for the December 2026 review: runs, writes, plans, approvals and the CLI."""

from __future__ import annotations

import http.client
import json
import os
import sqlite3
import subprocess
import threading
import time
import urllib.error
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from xml.etree import ElementTree

import pytest

from foreman import agent, auth, cli, config, dashboard, gateway, proactive, service, team
from foreman import policy as pol
from foreman.connectors import gather
from foreman.connectors.git import GitConnector
from foreman.connectors.github import GitHubConnector
from foreman.connectors.jira import JiraConnector
from foreman.connectors.kb import KBConnector
from foreman.errors import BadFile, UserError
from foreman.events import Event, Tool
from foreman.gateway import Gateway, NoProviderError, Provider
from foreman.memory import Memory
from foreman.runtime import ATTENTION, DONE, FAILED, RUNNING, Runtime
from foreman.store import Store

NOW = datetime.now().astimezone()
NOON = NOW.replace(hour=12)


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("FOREMAN_HOME", str(tmp_path))
    (tmp_path / "config.toml").write_text("github = false\n", encoding="utf-8")
    return tmp_path


@pytest.fixture
def store():
    with Store() as s:
        yield s


class LLM:
    """Replays answers; an exception in the list is raised, a function gets the messages."""

    def __init__(self, *answers):
        self.answers, self.seen, self.run_ids = list(answers), [], []

    def complete(self, messages, tools=None, use_cache=True, temperature=0.2, run_id=None):
        self.seen.append([dict(m) for m in messages])
        self.run_ids.append(run_id)
        answer = self.answers.pop(0)
        if isinstance(answer, BaseException):
            raise answer
        return answer


def call(name, args):
    fn = {"name": name, "arguments": json.dumps(args)}
    return {"content": None, "tool_calls": [{"id": "c", "function": fn}]}


def write_tool(fn):
    return Tool("post", "", {"type": "object"}, fn, writes=True)


ALLOW = pol.Policy(default_write="allow")


# --- a write whose answer never came -----------------------------------------------------

LOST = [
    subprocess.TimeoutExpired("gh", 60),
    TimeoutError("read timed out"),
    ConnectionResetError("reset"),
    http.client.RemoteDisconnected("closed"),
    urllib.error.URLError(TimeoutError("timed out")),
    urllib.error.HTTPError("https://x", 502, "bad gateway", None, None),
]


@pytest.mark.parametrize("lost", LOST, ids=lambda e: type(e).__name__)
def test_a_write_with_a_lost_reply_is_not_sent_again(store, lost):
    sent = []

    def post(**kw):
        sent.append(kw)
        raise lost

    llm = LLM(call("post", {"b": 1}), call("post", {"b": 1}), {"content": "ok"})
    res = agent.run("q", [write_tool(post)], llm, store, policy=ALLOW)
    assert (len(sent), res.status) == (1, ATTENTION)
    # and a plain resume asks again instead of sending
    agent.resume(res.run_id, [write_tool(post)], llm, store, policy=ALLOW)
    assert len(sent) == 1
    rt = Runtime(store.db)
    rt.settle(res.run_id, "yes")
    llm.answers = [{"content": "done"}]
    assert agent.resume(res.run_id, [write_tool(post)], llm, store, policy=ALLOW).status == DONE
    assert len(sent) == 1


REFUSED = [
    RuntimeError("gh: not found"),
    ConnectionRefusedError("refused"),
    urllib.error.URLError(ConnectionRefusedError("refused")),
    urllib.error.HTTPError("https://x", 422, "bad request", None, None),
]


@pytest.mark.parametrize("refused", REFUSED, ids=lambda e: type(e).__name__)
def test_a_write_that_was_refused_is_reported_to_the_model(store, refused):
    def post(**kw):
        raise refused

    llm = LLM(call("post", {}), {"content": "could not post"})
    res = agent.run("q", [write_tool(post)], llm, store, policy=ALLOW)
    assert res.status == DONE and "error: " in llm.seen[1][-1]["content"]


def test_a_read_that_times_out_is_reported_to_the_model(store):
    def read(**kw):
        raise TimeoutError

    tool = Tool("read", "", {"type": "object"}, read)
    res = agent.run("q", [tool], LLM(call("read", {}), {"content": "slow"}), store)
    assert res.status == DONE


# --- runs whose process died ---------------------------------------------------------------


def _dead(rt, agent_name="ask", *, side_effect=None, text="q"):
    """A run left `running`: its process died and its lease expired."""
    rid = rt.create(agent_name, text)

    def die():
        raise KeyboardInterrupt

    def body(ctx):
        ctx.step("tool", "post", {}, die, side_effect=bool(side_effect))

    with pytest.raises(KeyboardInterrupt):
        rt.execute(rid, body)
    rt.db.execute("UPDATE runs2 SET status=?, updated=0 WHERE id=?", (RUNNING, rid))
    rt.db.execute("DELETE FROM run_leases")
    rt.db.commit()
    return rid


@pytest.mark.parametrize(
    ("name", "write", "status", "says"),
    [
        ("ask", True, ATTENTION, "foreman confirm"),
        ("ask", False, ATTENTION, "foreman resume"),
        ("mcp_tool", False, FAILED, "call it again"),
        ("mcp_proxy_tool", True, ATTENTION, "foreman confirm"),
    ],
)
def test_a_dead_run_says_what_to_do(store, name, write, status, says):
    rt = Runtime(store.db)
    rid = _dead(rt, name, side_effect=write)
    assert rt.mark_stalled() == [rid]
    info = rt.get(rid)
    assert info.status == status and says in info.error
    assert rt.mark_stalled() == []


def test_live_and_queued_runs_are_left_alone(store):
    rt = Runtime(store.db)
    live, queued, fresh = rt.create("ask", "a"), rt.create("ask", "b", queued=True), None
    rt.enqueue(queued)
    fresh = rt.create("ask", "c")
    now = time.time()
    rt.db.execute("UPDATE runs2 SET status=?, updated=0 WHERE id IN (?,?)", (RUNNING, live, queued))
    rt.db.execute("UPDATE runs2 SET status=? WHERE id=?", (RUNNING, fresh))
    rt.db.execute(
        "INSERT INTO run_leases (run_id, owner_id, acquired_at, expires_at) VALUES (?,?,?,?)",
        (live, "w", now, now + 30),
    )
    rt.db.commit()
    assert rt.mark_stalled() == []


def test_settle_refuses_an_interrupted_read(store):
    rt = Runtime(store.db)
    rid = _dead(rt, side_effect=False)
    rt.mark_stalled()
    with pytest.raises(LookupError):
        rt.settle(rid, "yes")


# --- plans -----------------------------------------------------------------------------------


def test_every_agent_gets_the_whole_attachment(store):
    text = "x" * 60_000 + "\nALICE: I will fix the login"
    plan = {"content": json.dumps({"steps": [{"agent": "researcher", "task": "make tickets"}]})}
    llm = LLM(plan, {"content": "done"})
    rt = Runtime(store.db)
    rid = team.run("tickets please", [], llm, rt, ALLOW, attachment=text)
    assert rt.get(rid).status == DONE
    assert "ALICE: I will fix the login" in llm.seen[1][1]["content"]
    assert len(llm.seen[0][1]["content"]) < 5000  # the planner needs only the beginning


def test_do_keeps_a_long_file_and_refuses_one_that_does_not_fit(home, tmp_path, capsys):
    f = tmp_path / "notes.txt"
    f.write_text("y" * 50_000 + "THE END", encoding="utf-8")
    assert cli.main(["do", "tickets", "--file", str(f), "--queue"]) == 0
    rid = capsys.readouterr().out.strip()
    with Store(home / "foreman.db") as s:
        assert "THE END" in Runtime(s.db).get(rid).input
    f.write_text("y" * 200_001, encoding="utf-8")
    assert cli.main(["do", "tickets", "--file", str(f), "--queue"]) == 1
    assert "limit" in capsys.readouterr().err


def test_a_plan_stopped_by_an_outage_can_be_resumed(store):
    rt = Runtime(store.db)
    llm = LLM(NoProviderError("all providers failed"), {"content": "reviewed"})
    rid = team.run("review", [], llm, rt, ALLOW, forced_agent="pr_reviewer")
    assert rt.get(rid).status == FAILED
    team.resume(rid, [], llm, rt, ALLOW)
    assert (rt.get(rid).status, rt.get(rid).output) == (DONE, "reviewed")


def test_a_finished_plan_retries_only_its_failed_step(store):
    """Step 0 posted something and finished, step 1 hit a bug, and the plan still answered."""
    sent = []
    post = Tool(
        "gh_pr_comment", "", {"type": "object"}, lambda **k: sent.append(k) or "ok", writes=True
    )
    steps = [{"agent": "pr_reviewer", "task": "comment"}, {"agent": "researcher", "task": "look"}]
    llm = LLM(
        {"content": json.dumps({"steps": steps})},
        call("gh_pr_comment", {"body": "hi"}),
        {"content": "commented"},
        KeyError("bug"),
        {"content": "half an answer"},
    )
    rt = Runtime(store.db)
    rid = team.run("x", [post], llm, rt, ALLOW)
    assert (rt.get(rid).status, rt.get(rid).output) == (DONE, "half an answer")
    assert team.failed_children(rt, rid) == [f"{rid}.1"]
    llm.answers = [{"content": "found it"}, {"content": "whole answer"}]
    team.resume(rid, [post], llm, rt, ALLOW)
    assert (rt.get(rid).status, rt.get(rid).output) == (DONE, "whole answer")
    assert len(sent) == 1 and llm.answers == [] and team.failed_children(rt, rid) == []
    team.resume(rid, [post], llm, rt, ALLOW)  # nothing failed: the answer is final
    assert rt.get(rid).output == "whole answer"


def test_a_plan_retries_two_failed_steps_in_a_row(store):
    steps = [{"agent": "pr_reviewer", "task": "a"}, {"agent": "researcher", "task": "b"}]
    llm = LLM({"content": json.dumps({"steps": steps})}, KeyError("1"), KeyError("2"),
              {"content": "bad"})  # fmt: skip
    rt = Runtime(store.db)
    rid = team.run("x", [], llm, rt, ALLOW)
    llm.answers = [{"content": "one"}, {"content": "two"}, {"content": "good"}]
    team.resume(rid, [], llm, rt, ALLOW)
    assert rt.get(rid).output == "good" and team.failed_children(rt, rid) == []


@pytest.mark.parametrize(
    ("stderr", "status"),
    [
        ('Post "https://api.github.com/graphql": EOF', ATTENTION),
        ('Post "https://api.github.com/graphql": read tcp: connection reset by peer', ATTENTION),
        ("HTTP 502: Bad Gateway (https://api.github.com/graphql)", ATTENTION),
        ("net/http: request canceled (Client.Timeout exceeded)", ATTENTION),
        ("error connecting to api.github.com", DONE),
        ("dial tcp 140.82.1.1:443: i/o timeout", DONE),
        ("HTTP 401: Bad credentials", DONE),
        ("GraphQL: Could not resolve to a PullRequest", DONE),
    ],
)
def test_a_comment_whose_reply_gh_lost_is_not_sent_again(store, stderr, status):
    ran = []

    def run(args, **k):
        ran.append(args)
        return SimpleNamespace(returncode=1, stdout="", stderr=stderr)

    tools = GitHubConnector(run=run, which=lambda _: "gh").tools()
    args = {"url": "https://github.com/o/r/pull/1", "body": "hi"}
    llm = LLM(call("gh_pr_comment", args), {"content": "could not"})
    assert agent.run("q", tools, llm, store, policy=ALLOW).status == status
    assert len(ran) == 1


def test_do_exits_1_when_a_step_failed(home, monkeypatch, capsys):
    from foreman.commands import run

    monkeypatch.setattr(run, "_llm_ready", lambda *a: True, raising=False)
    monkeypatch.setenv("OPENAI_API_KEY", "x")
    monkeypatch.setattr(Gateway, "complete", lambda *a, **k: (_ for _ in ()).throw(KeyError("bug")))
    assert cli.main(["do", "x", "--agent", "researcher", "--detach"]) == 1
    assert "step(s) failed" in capsys.readouterr().err


def test_max_steps_is_a_flag_and_a_resume_can_raise_it(store):
    tool = Tool("look", "", {"type": "object"}, lambda **k: "more")
    llm = LLM(call("look", {}), call("look", {"n": 2}), {"content": "found"})
    res = agent.run("q", [tool], llm, store, max_steps=2)
    assert res.status == FAILED and f"foreman resume {res.run_id} --max-steps 4" in res.answer
    done = service.resume_run(res.run_id, [tool], llm, store, ALLOW, max_steps=4)
    assert (done.status, done.answer) == (DONE, "found")


# --- standup --------------------------------------------------------------------------------


def test_a_standup_stopped_after_collecting_can_be_resumed(home, monkeypatch):
    from foreman.commands import common

    collected = []

    def once(conns, since, **kw):
        collected.append(since)
        return [Event("git", "commit", "fix login", NOW, project="app")], {}

    monkeypatch.setattr(common.connectors, "gather", once)
    real = common.standup.write
    monkeypatch.setattr(common.standup, "write", lambda *a: (_ for _ in ()).throw(OSError("down")))
    with Store(home / "foreman.db") as s:
        with pytest.raises(RuntimeError):
            common._standup_text(config.load(), Gateway(s, []), [], 1, True, s)
        rt = Runtime(s.db)
        rid = rt.list(1)[0].id
        monkeypatch.setattr(common.standup, "write", real)
        res = service.resume_run(rid, [], Gateway(s, []), s, ALLOW)
        assert res.status == DONE and "fix login" in res.answer
    assert len(collected) == 1


def test_standup_costs_are_logged_to_its_run(store, monkeypatch):
    monkeypatch.setenv("K_P", "x")
    reply = {"choices": [{"message": {"content": "ok"}}], "usage": {}}
    gw = Gateway(store, [Provider("p", "https://p/v1", "K_P", "m")], post=lambda *a: reply)
    gw.for_run("r1").complete([{"role": "user", "content": "q"}])
    assert store.db.execute("SELECT run_id FROM llm_calls").fetchone()[0] == "r1"


# --- confirm / approve on the command line --------------------------------------------------


def test_confirm_does_not_claim_to_have_recorded_nothing(home, capsys):
    assert cli.main(["confirm", "nope", "yes"]) == 1  # a mistyped id
    with Store(home / "foreman.db") as s:
        rid = Runtime(s.db).create("ask", "q")
    assert cli.main(["confirm", rid, "yes"]) == 0
    assert "nothing recorded" in capsys.readouterr().out


def test_confirm_is_refused_while_the_write_is_still_running(home):
    with Store(home / "foreman.db") as s:
        rt = Runtime(s.db)
        rid = rt.create("ask", "q")
        codes = []

        def body(ctx):
            return ctx.step(
                "tool",
                "w",
                {},
                lambda: codes.append(cli.main(["confirm", rid, "no"])) or "sent",
                side_effect=True,
            )

        assert rt.execute(rid, body).status == DONE
    assert codes == [1]


def test_approve_tells_how_to_continue(home, capsys):
    with Store(home / "foreman.db") as s:
        rt = Runtime(s.db)
        rid = rt.create("ask", "q")
        rt.execute(rid, lambda ctx: str(ctx.approval("post", {"body": "z" * 900 + "TAIL"})))
    cli.main(["approvals"])
    assert "TAIL" in capsys.readouterr().out  # never hide the end of what gets approved
    cli.main(["approve", "1"])
    assert f"foreman resume {rid}" in capsys.readouterr().out


# --- dashboard ------------------------------------------------------------------------------


@pytest.fixture
def dash(tmp_path):
    resumed = []
    app = dashboard.App(tmp_path / "f.db", tmp_path, resumed.append)
    httpd = dashboard.serve(app, 0)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    port = httpd.server_address[1]

    def post(path, body):
        c = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        c.request(
            "POST",
            path,
            json.dumps(body),
            {"X-Foreman-Token": app.token, "Content-Type": "application/json"},
        )
        r = c.getresponse()
        return r.status, json.loads(r.read())

    with Store(tmp_path / "f.db") as s:
        yield SimpleNamespace(app=app, post=post, rt=Runtime(s.db), resumed=resumed)
    httpd.shutdown()
    httpd.server_close()


@pytest.mark.parametrize("answer", ["false", "no", 0, 1, None, [], {}])
def test_approve_needs_a_real_boolean(dash, answer):
    rid = dash.rt.create("x", "y")
    dash.rt.execute(rid, lambda ctx: str(ctx.approval("w", {})))
    assert dash.post("/api/approvals/1", {"approve": answer})[0] == 400
    assert dash.post("/api/approvals/1", {})[0] == 400
    assert len(dash.rt.pending_approvals()) == 1


def test_the_dashboard_finds_and_resumes_a_dead_run(dash):
    rid = _dead(dash.rt, side_effect=False)
    dash.app.summary()
    assert dash.rt.get(rid).status == ATTENTION
    assert dash.app.run(rid)["resumable"] is True
    assert dash.post(f"/api/runs/{rid}/resume", {}) == (200, {"run_id": rid, "resuming": True})
    for _ in range(50):
        if dash.resumed:
            break
        time.sleep(0.05)
    assert dash.resumed == [rid]


def test_the_resume_button_in_a_real_browser(dash):
    sync_api = pytest.importorskip("playwright.sync_api")
    rid = _dead(dash.rt, side_effect=False, text="find the slow query")
    httpd = dashboard.serve(dash.app, 0)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    try:
        with sync_api.sync_playwright() as p:
            browser = p.chromium.launch()
            page = browser.new_page()
            page.set_default_timeout(10_000)
            errors = []
            page.on("pageerror", lambda e: errors.append(str(e)))
            page.goto(f"http://127.0.0.1:{httpd.server_address[1]}/")
            page.get_by_text("find the slow query").first.click()
            page.get_by_role("button", name="Resume").click()
            for _ in range(50):
                if dash.resumed:
                    break
                page.wait_for_timeout(100)
            browser.close()
    finally:
        httpd.shutdown()
        httpd.server_close()
    assert dash.resumed == [rid] and errors == []


def test_the_dashboard_does_not_resume_over_an_open_question(dash):
    rid = _dead(dash.rt, side_effect=True)
    dash.app.summary()
    assert [r["run_id"] for r in dash.app.interrupted()] == [rid]
    assert dash.post(f"/api/runs/{rid}/resume", {})[0] == 409
    done = dash.rt.create("ask", "q")
    dash.rt.execute(done, lambda ctx: "ok")
    assert dash.post(f"/api/runs/{done}/resume", {})[0] == 409
    with pytest.raises(PermissionError):
        dash.app.resume(rid, "someone-else")


def test_the_page_updates_when_a_step_finishes(dash):
    seen = []

    def body(ctx):
        ctx.step("tool", "a", {}, lambda: seen.append(dash.app.version()) or "x")
        seen.append(dash.app.version())
        return "ok"

    dash.rt.execute(dash.rt.create("ask", "q"), body)
    assert seen[0] != seen[1]


# --- sign-in ----------------------------------------------------------------------------------


def _oidc(allowed):
    return auth.OIDC("https://i", "c", redirect_uri="http://x/cb", allowed=allowed)


@pytest.mark.parametrize(
    ("allowed", "claims", "ok"),
    [
        (["me@x.com"], {"email": "Me@x.com", "email_verified": True}, True),
        (["me@x.com"], {"email": "me@x.com", "email_verified": False}, False),
        (["me@x.com"], {"email": "me@x.com"}, False),
        (["@x.com"], {"email": "a@x.com", "email_verified": True}, True),
        (["@x.com"], {"email": "a@evil-x.com", "email_verified": True}, False),
        (["@x.com"], {"email": "a@x.com.evil.org", "email_verified": True}, False),
        (["sub:42"], {"sub": "42"}, True),
        (["sub:42"], {"sub": "43", "email": "sub:42", "email_verified": True}, False),
        (["*"], {"sub": "9"}, True),
        ([], {"sub": "9"}, False),
    ],
)
def test_only_listed_people_may_sign_in(allowed, claims, ok):
    if ok:
        _oidc(allowed).check_allowed(claims)
    else:
        with pytest.raises(auth.AuthError):
            _oidc(allowed).check_allowed(claims)


def test_sign_in_needs_a_list_of_people(home, monkeypatch):
    from foreman.commands import common

    monkeypatch.setenv("FOREMAN_OIDC_ISSUER", "https://i")
    monkeypatch.setenv("FOREMAN_OIDC_CLIENT_ID", "c")
    monkeypatch.setenv("FOREMAN_OIDC_REDIRECT_URI", "http://127.0.0.1/auth/callback")
    monkeypatch.delenv("FOREMAN_OIDC_ALLOWED", raising=False)
    with pytest.raises(UserError, match="oidc_allowed"):
        common._start_dashboard(config.load(), lambda rid: None, bind="127.0.0.1", port=0)


def test_a_verified_token_is_not_hashed_again_but_revoking_still_works(monkeypatch):
    db = sqlite3.connect(":memory:")
    auth.AuthStore.ensure_schema(db)
    a = auth.AuthStore(db)
    value, rec = a.token_create("me", "t", frozenset({"read"}), None)
    assert a.token_lookup(value)
    monkeypatch.setattr(auth.hashlib, "pbkdf2_hmac", lambda *x, **k: pytest.fail("hashed again"))
    assert a.token_lookup(value)
    a.token_revoke(rec["id"], "me")
    assert not a.token_lookup(value)


# --- policy and config --------------------------------------------------------------------------


def test_a_misspelled_policy_key_is_an_error(tmp_path):
    f = tmp_path / "policy.toml"
    f.write_text('[tool]\ngh_pr_comment = "deny"\n', encoding="utf-8")
    with pytest.raises(BadFile, match="tool"):
        pol.load(f)


def test_connectors_names_rules_that_match_no_tool(home, capsys):
    (home / "policy.toml").write_text('[tools]\ngh_pr_coment = "deny"\n', encoding="utf-8")
    assert cli.main(["connectors"]) == 0
    assert "gh_pr_coment" in capsys.readouterr().out


def test_config_reports_unknown_and_wrong_settings(tmp_path, caplog):
    f = tmp_path / "config.toml"
    f.write_text('repo = ["C:/a"]\n', encoding="utf-8")
    config.load(f)
    assert "repo" in caplog.text
    f.write_text('repos = "C:/a"\n', encoding="utf-8")
    with pytest.raises(BadFile, match="repos"):
        config.load(f)


def test_a_bad_port_in_the_environment_is_a_clear_error(home, monkeypatch, capsys):
    monkeypatch.setenv("FOREMAN_MCP_PORT", "abc")
    assert cli.main(["runs"]) == 1
    assert "FOREMAN_MCP_PORT" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("pattern", "value", "hit"),
    [("^(main|master)$", "main", True), ("^(foo|bar)?baz$", "baz", True), ("a+$", "b", False)],
)
def test_a_simple_rule_needs_no_extra_process(monkeypatch, pattern, value, hit):
    monkeypatch.setattr(pol.subprocess, "run", lambda *a, **k: pytest.fail("started a process"))
    rule = pol.ArgRule(tool="t", key="k", pattern=pattern, decision="deny", kind="regex")
    assert rule.matches("t", {"k": value}) is hit


@pytest.mark.parametrize("pattern", ["a+b+$", "(a|b)c{2}d*", r"[+]+x+", "a.*b.*c"])
def test_a_rule_with_several_repeats_keeps_its_time_limit(pattern):
    assert not pol._runs_inline(pattern, "x")
    assert not pol._runs_inline("a+$", "x" * 5000)


# --- connectors ---------------------------------------------------------------------------------

EVIL = [
    "https://evil.example/o/r/pull/1",
    "https://github.com.evil.example/o/r/pull/1",
    "https://github.com@evil.example/o/r/pull/1",
    "http://github.com/o/r/pull/1",
    "https://github.com:444/o/r/pull/1",
    "https://github.com/o/r/issues/1",
    "--repo=evil/x",
    "57",
]


@pytest.mark.parametrize("url", EVIL)
def test_pr_tools_only_reach_known_hosts(url):
    def run(*a, **k):
        pytest.fail("gh was started")

    for tool in GitHubConnector(run=run, which=lambda _: "gh").tools():
        args = {"url": url, "body": "x"} if tool.writes else {"url": url}
        with pytest.raises(ValueError, match="pull request URL"):
            tool.fn(**args)


def test_pr_tools_accept_a_configured_enterprise_host():
    ran = []

    def run(args, **k):
        ran.append(args)
        return SimpleNamespace(returncode=0, stdout="posted", stderr="")

    c = GitHubConnector(run=run, which=lambda _: "gh", hosts=["git.corp.example"])
    tool = {t.name: t for t in c.tools()}["gh_pr_comment"]
    tool.fn(url="https://git.corp.example/o/r/pull/7/files?w=1", body="hi")
    assert "https://git.corp.example/o/r/pull/7" in ran[0]


def _gh(asked_at):
    pr = {
        "url": "https://github.com/o/r/pull/1",
        "title": "Add cache",
        "createdAt": "2026-01-01T00:00:00Z",
        "updatedAt": "2026-12-25T00:00:00Z",
        "state": "OPEN",
        "repository": {"nameWithOwner": "o/r"},
    }
    asked = {"createdAt": asked_at, "requestedReviewer": {"login": "me"}}
    team_asked = {"createdAt": "2026-12-25T23:00:00Z", "requestedReviewer": {}}
    graph = {
        "data": {
            "viewer": {"login": "me"},
            "search": {
                "nodes": [{"url": pr["url"], "timelineItems": {"nodes": [asked, team_asked]}}]
            },
        }
    }
    calls = []

    def run(args, **k):
        calls.append(args)
        out = graph if "graphql" in args else [pr] if "--review-requested=@me" in args else []
        return SimpleNamespace(returncode=0, stdout=json.dumps(out), stderr="")

    return run, calls


def test_waiting_time_counts_from_the_review_request():
    run, calls = _gh("2026-12-25T10:00:00Z")
    c = GitHubConnector(run=run, which=lambda _: "gh")
    events, errors = gather([c], NOW - timedelta(days=30), alerts_only=True)
    assert errors == {} and [e.when.isoformat()[:13] for e in events] == ["2026-12-25T10"]
    assert not any("--reviewed-by=@me" in a for a in calls)  # not needed for alerts
    first = proactive.review_waiting(events, events[0].when + timedelta(hours=5), 4)
    again, _ = gather([GitHubConnector(run=_gh("2026-12-26T10:00:00Z")[0], which=lambda _: "gh")],
                      NOW - timedelta(days=30), alerts_only=True)  # fmt: skip
    second = proactive.review_waiting(again, again[0].when + timedelta(hours=5), 4)
    assert first[0].key != second[0].key  # a second request alerts again


def _repo(path, message):
    def git(*a):
        subprocess.run(["git", "-C", str(path), *a], check=True, capture_output=True)

    path.mkdir()
    git("init", "-q")
    git("config", "user.email", "t@t")
    git("config", "user.name", "T")
    (path / "f.txt").write_text("1")
    git("add", ".")
    git("commit", "-qm", message)
    return git


def test_stashes_and_a_missing_repo_do_not_spoil_the_standup(tmp_path):
    git = _repo(tmp_path / "app", "real work")
    (tmp_path / "app" / "f.txt").write_text("2")
    git("stash")
    c = GitConnector([str(tmp_path / "gone"), str(tmp_path / "app")])
    events, errors = gather([c], NOW - timedelta(hours=1))
    assert [e.title for e in events] == ["real work"]
    assert "gone" in errors["git"]


def test_cut_output_says_so(tmp_path):
    _repo(tmp_path / "app", "x")
    (tmp_path / "app" / "f.txt").write_text("\n".join(f"line {i}" for i in range(20_000)))
    diff = {t.name: t for t in GitConnector([str(tmp_path / "app")]).tools()}["git_diff"]
    assert "f.txt" in diff.fn(repo="app") and "20000" in diff.fn(repo="app")
    (tmp_path / "long.md").write_text("a" * 12_000 + "THE REST", encoding="utf-8")
    read = {t.name: t for t in KBConnector(str(tmp_path)).tools()}["kb_read"].fn
    assert "offset=12000" in read(path="long.md")
    assert read(path="long.md", offset=12_000) == "THE REST"


def test_jira_looks_back_as_far_as_the_standup(monkeypatch):
    for k, v in {"BASE_URL": "https://x.example", "EMAIL": "a@b", "API_TOKEN": "t"}.items():
        monkeypatch.setenv(f"JIRA_{k}", v)
    c = JiraConnector(config.Config().jira_jql)
    asked = []
    monkeypatch.setattr(c, "_search", lambda jql, *a: asked.append(jql) or [])
    c.collect(NOW - timedelta(days=2, hours=9))
    assert "-3d" in asked[0]


# --- memory, alerts, gateway, worker ------------------------------------------------------------


def test_a_missing_vault_keeps_the_index(store, tmp_path):
    vault = tmp_path / "kb"
    vault.mkdir()
    (vault / "a.md").write_text("# Redis\nuse a pool", encoding="utf-8")
    mem = Memory(store.db)
    mem.index_vault(vault)
    before = mem.stats()["chunks"]
    with pytest.raises(UserError):
        mem.index_vault(tmp_path / "unplugged")
    (vault / "a.md").unlink()
    with pytest.raises(UserError):
        mem.index_vault(vault)
    assert mem.stats()["chunks"] == before > 0


def test_output_of_a_wrapped_server_is_not_memory(store):
    rt = Runtime(store.db)
    rt.execute(rt.create("mcp_proxy_tool", "{}"), lambda ctx: "quokka password list")
    mem = Memory(store.db)
    mem.index_runs()
    assert mem.stats()["chunks"] == 0


def test_an_alert_the_webhook_lost_is_sent_later(store):
    cfg = SimpleNamespace(review_wait_hours=4, standup_at="23:59")
    event = Event("github", "ci_failed", "x", NOW, url="u")
    answers = [False, True]
    for expected in (0, 1, 0):
        sent = proactive.tick([event], NOON, cfg, store, lambda: "", lambda a: answers.pop(0))
        assert len(sent) == expected


def test_watch_reports_runs_that_wait_for_you_once(store):
    rt = Runtime(store.db)
    rid = rt.create("ask", "q")
    rt.execute(rid, lambda ctx: str(ctx.approval("post", {"body": "private text"})))
    stuck = _dead(rt, side_effect=True)
    cfg = SimpleNamespace(review_wait_hours=4, standup_at="23:59")
    got = []
    for _ in range(2):
        proactive.tick([], NOON, cfg, store, lambda: "", got.append)
    assert len(got) == 2 and any(stuck in a.body for a in got)
    assert not any("private text" in a.body for a in got)  # may go to a webhook


def test_a_local_model_server_needs_no_key(store, monkeypatch):
    monkeypatch.setenv("FOREMAN_LLM_BASE_URL", "http://localhost:11434/v1/")
    monkeypatch.setenv("FOREMAN_LLM_MODEL", "qwen3")
    monkeypatch.delenv("FOREMAN_LLM_API_KEY", raising=False)
    seen = []

    def post(url, body, key, timeout):
        seen.append((url, body["model"]))
        return {"choices": [{"message": {"content": "hi"}}]}

    gw = Gateway(store, gateway._custom(), post=post)
    assert gw.complete([{"role": "user", "content": "q"}])["content"] == "hi"
    assert seen[0][0].startswith("http://localhost:11434/v1") and seen[0][1] == "qwen3"


def test_a_worker_reports_and_survives_a_lost_database(monkeypatch, tmp_path, capsys):
    from foreman import worker

    stop, real, n = threading.Event(), Runtime.claim_next, []

    def claim(self, *a):
        n.append(self)
        if len(n) == 1:
            raise sqlite3.OperationalError("server closed the connection unexpectedly")
        stop.set()
        return real(self, *a)

    monkeypatch.setattr(Runtime, "claim_next", claim)
    worker.serve(str(tmp_path / "f.db"), lambda rid: "done", poll=0.01, stop=stop)
    assert "closed the connection" in capsys.readouterr().err
    assert n[0] is not n[1]  # a new connection


def test_only_a_lock_looks_like_an_empty_queue(store, monkeypatch):
    rt = Runtime(store.db)

    class Broken:
        def __init__(self, message):
            self.message = message

        def execute(self, *a):
            raise sqlite3.OperationalError(self.message)

        def rollback(self):
            pass

    rt.db = Broken("database is locked")
    assert rt.claim_next("w", 60) is None
    rt.db = Broken("the connection is closed")
    with pytest.raises(sqlite3.OperationalError):
        rt.claim_next("w", 60)


def test_configured_owner_sees_runs_started_in_the_terminal(home, capsys):
    (home / "config.toml").write_text('github = false\nowner = "alice"\n', encoding="utf-8")
    assert cli.main(["ask", "q", "--queue"]) == 0
    rid = capsys.readouterr().out.strip()
    with Store(home / "foreman.db") as s:
        assert Runtime(s.db).owner(rid) == "alice"


def test_an_old_database_gets_the_new_columns(tmp_path):
    path = tmp_path / "old.db"
    db = sqlite3.connect(path)
    db.execute(
        "CREATE TABLE steps (run_id TEXT, seq INTEGER, kind TEXT, name TEXT, input TEXT, "
        "output TEXT, status TEXT, started REAL, finished REAL, PRIMARY KEY (run_id, seq))"
    )
    db.execute("INSERT INTO steps VALUES ('r',0,'tool','w','{}',NULL,'started',1,NULL)")
    db.commit()
    Runtime(db)
    assert db.execute("SELECT writes FROM steps").fetchone() == (None,)
    db.close()


# --- startup task -------------------------------------------------------------------------------


@pytest.mark.skipif(os.name != "nt", reason="Windows Task Scheduler")
def test_startup_task_has_no_admin_rights_and_keeps_its_settings(home, monkeypatch):
    from foreman.commands import mcp_serve

    made = []

    def run(cmd, **k):
        if "/Create" in cmd:
            made.append(Path(cmd[cmd.index("/XML") + 1]).read_text(encoding="utf-16"))
        return SimpleNamespace(returncode=1 if "/Query" in cmd else 0, stdout="", stderr="")

    monkeypatch.setenv("USERNAME", "a & b")
    monkeypatch.setattr(mcp_serve.subprocess, "run", run)
    assert cli.main(["mcp-serve", "--port", "9123", "install-startup"]) == 0
    task = ElementTree.fromstring(made[0].partition("?>")[2])
    text = {e.tag.rpartition("}")[2]: e.text for e in task.iter()}
    assert text["RunLevel"] == "LeastPrivilege" and text["UserId"].endswith("a & b")
    assert "--port 9123" in text["Arguments"] and str(home.resolve()) in text["Arguments"]


def test_token_create_does_not_give_approval_rights_by_default(home, capsys):
    assert cli.main(["token", "create", "--name", "ci"]) == 0
    with Store(home / "foreman.db") as s:
        scopes = s.db.execute("SELECT scopes FROM api_tokens").fetchone()[0]
    assert "approve" not in scopes
