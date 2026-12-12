"""Statement coverage for the split CLI command modules (run, serve, ops, common).

The CLI was split out of cli.py; cli.py re-exports every handler for compatibility,
so these tests call through `foreman.cli` and exercise the domain modules.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from foreman import cli, config
from foreman.events import Tool
from foreman.gateway import Gateway
from foreman.runtime import DONE, FAILED, WAITING, Runtime
from foreman.store import Store

EVALS_ROOT = Path(__file__).resolve().parent.parent / "evals"
NO_KEYS = (
    "GROQ_API_KEY",
    "OPENROUTER_API_KEY",
    "OPENAI_API_KEY",
    "JIRA_BASE_URL",
    "JIRA_EMAIL",
    "JIRA_API_TOKEN",
    "FOREMAN_MCP_TOKEN",
    "FOREMAN_ALLOW_AUTO_APPROVE",
    "FOREMAN_DB_URL",
)


@pytest.fixture
def home(tmp_path, monkeypatch):
    """Isolated FOREMAN_HOME with no config keys and no LLM env keys."""
    monkeypatch.setenv("FOREMAN_HOME", str(tmp_path))
    for key in NO_KEYS:
        monkeypatch.delenv(key, raising=False)
    (tmp_path / "config.toml").write_text("github = false\n", encoding="utf-8")
    return tmp_path


@pytest.fixture(autouse=True)
def _close_cli_stores():
    """Close stores the handlers leave in the module-level _OPEN list."""
    yield
    while cli._OPEN:
        cli._OPEN.pop().close()


def _waiting_run(db_path) -> str:
    """Create a run suspended on a durable tool approval (item id 1)."""
    with Store(db_path) as store:
        rt = Runtime(store.db)
        rid = rt.create("ask", "post a comment")
        info = rt.execute(
            rid,
            lambda ctx: "yes" if ctx.approval("gh_pr_comment", {"body": "x"}) else "no",
        )
        assert info.status == WAITING
    return rid


# --- run.py ------------------------------------------------------------------------


def test_cmd_queue_empty(home, capsys):
    assert cli.cmd_queue(SimpleNamespace()) == 0
    assert "queue empty" in capsys.readouterr().out


def test_cmd_runs_empty(home):
    assert cli.cmd_runs(SimpleNamespace(n=5)) == 0


def test_cmd_approvals_empty(home, capsys):
    assert cli.cmd_approvals(SimpleNamespace()) == 0
    assert "no pending approvals" in capsys.readouterr().out


def test_cmd_confirm_records_unknown_run(home, capsys):
    assert cli.cmd_confirm(SimpleNamespace(run_id="r1", happened="no")) == 0
    assert "recorded" in capsys.readouterr().out


def test_cmd_decide_approve(home, capsys):
    rid = _waiting_run(home / "foreman.db")
    args = SimpleNamespace(approval_id=1, cmd="approve", resume=False)
    assert cli.cmd_decide(args) == 0
    assert f"approved #1 (run {rid})" in capsys.readouterr().out


def test_cmd_decide_resume_delegates_to_resume(home, capsys):
    rid = _waiting_run(home / "foreman.db")
    args = SimpleNamespace(approval_id=1, cmd="approve", resume=True)
    # The journal was written by a bare body, so replay diverges: the resume is
    # reported as a failed run (rc 1) rather than silently succeeding.
    assert cli.cmd_decide(args) == 1
    assert f"[run {rid}: failed]" in capsys.readouterr().err


def test_cmd_resume_done_run(home, capsys):
    with Store(home / "foreman.db") as store:
        rt = Runtime(store.db)
        rid = rt.create("ask", "q")
        assert rt.execute(rid, lambda ctx: "finished").status == DONE
    assert cli.cmd_resume(SimpleNamespace(run_id=rid, detach=True)) == 0
    assert "finished" in capsys.readouterr().out


def test_cmd_show_prints_run_and_output(home, capsys):
    with Store(home / "foreman.db") as store:
        rt = Runtime(store.db)
        rid = rt.create("ask", "show me")
        rt.execute(rid, lambda ctx: "the output")
    assert cli.cmd_show(SimpleNamespace(run_id=rid)) == 0
    out = capsys.readouterr().out
    assert "show me" in out and "the output" in out


def test_cmd_worker_rejects_bad_concurrency(home, capsys):
    args = SimpleNamespace(concurrency=0, once=True, poll=0.01)
    assert cli.cmd_worker(args) == 2
    assert "--concurrency must be >= 1" in capsys.readouterr().err


def test_cmd_worker_once_empty_queue(home, capsys):
    args = SimpleNamespace(concurrency=1, once=True, poll=0.01)
    assert cli.cmd_worker(args) == 0
    assert "processed 0 run(s)" in capsys.readouterr().err


def test_cmd_ask_queue_enqueues_run(home, capsys):
    args = SimpleNamespace(question="q", yes=False, detach=False, queue=True)
    assert cli.cmd_ask(args) == 0
    rid = capsys.readouterr().out.strip()
    with Store(home / "foreman.db") as store:
        assert Runtime(store.db).queue_list()[0][0] == rid


def test_cmd_do_queue_with_attached_file(home, tmp_path, capsys):
    attached = tmp_path / "notes.txt"
    attached.write_text("transcript body", encoding="utf-8")
    args = SimpleNamespace(
        goal="g", file=str(attached), agent=None, queue=True, yes=False, detach=False
    )
    assert cli.cmd_do(args) == 0
    rid = capsys.readouterr().out.strip()
    with Store(home / "foreman.db") as store:
        info = Runtime(store.db).get(rid)
    assert info.agent == "plan" and "transcript body" in info.input


def test_cmd_ask_without_llm_key_exits_2(home, capsys):
    args = SimpleNamespace(question="q", yes=False, detach=False, queue=False)
    assert cli.cmd_ask(args) == 2
    assert "no LLM key" in capsys.readouterr().err


def test_cmd_do_without_llm_key_exits_2(home, capsys):
    args = SimpleNamespace(goal="g", file=None, agent=None, queue=False, yes=False, detach=False)
    assert cli.cmd_do(args) == 2
    assert "no LLM key" in capsys.readouterr().err


# --- serve.py ----------------------------------------------------------------------


def test_cmd_demo_refuses_real_home(home, capsys):
    args = SimpleNamespace(home=str(Path.home() / ".foreman"), no_serve=True)
    assert cli.cmd_demo(args) == 2
    assert "refusing" in capsys.readouterr().err


def test_cmd_demo_builds_sandbox_without_serving(home, tmp_path, capsys):
    demo_home = tmp_path / "demo-home"
    args = SimpleNamespace(home=str(demo_home), no_serve=True)
    assert cli.cmd_demo(args) == 0
    assert "demo sandbox" in capsys.readouterr().out
    assert (demo_home / "foreman.db").exists()


def test_cmd_mcp_http_on_public_bind_needs_token(home, capsys):
    args = SimpleNamespace(
        http=True, port=0, bind="0.0.0.0", token=None, allow_unauthenticated=False
    )
    assert cli.cmd_mcp(args) == 2
    assert "--token" in capsys.readouterr().err


def test_cmd_proxy_without_downstream_exits_2(home, capsys):
    args = SimpleNamespace(
        downstream=[],
        policy=None,
        audit_log=None,
        output_limit=1024,
        response_timeout=5.0,
        dashboard=False,
        bind="127.0.0.1",
        port=0,
    )
    assert cli.cmd_proxy(args) == 2
    assert "provide a downstream command" in capsys.readouterr().err


# --- ops.py ------------------------------------------------------------------------


def test_cmd_connectors_prints_status(home, capsys):
    assert cli.cmd_connectors(SimpleNamespace()) == 0
    out = capsys.readouterr().out
    assert "off  git" in out and "none (plain mode)" in out


def test_cmd_standup_copy_reports_clipboard(home, monkeypatch, capsys):
    from foreman.commands import ops

    args = SimpleNamespace(days=1, no_llm=True, copy=True)
    copies = iter([True, False])
    monkeypatch.setattr(ops, "_copy_to_clipboard", lambda text: next(copies))
    assert cli.cmd_standup(args) == 0
    err = capsys.readouterr().err
    assert "[plain mode]" in err and "copied to clipboard" in err
    assert cli.cmd_standup(args) == 0
    assert "clipboard copy failed" in capsys.readouterr().err


def test_cmd_eval_no_cases_exits_2(home, tmp_path, capsys):
    args = SimpleNamespace(
        dir=str(tmp_path / "empty-evals"),
        agent=None,
        record=False,
        live=False,
        repeat=1,
        judge=False,
        json=None,
        update_baseline=False,
    )
    assert cli.cmd_eval(args) == 2
    assert "no eval cases under" in capsys.readouterr().err


def test_cmd_eval_repeat_needs_record(home, capsys):
    args = SimpleNamespace(
        dir=str(EVALS_ROOT),
        agent=None,
        record=False,
        live=False,
        repeat=2,
        judge=False,
        json=None,
        update_baseline=False,
    )
    assert cli.cmd_eval(args) == 2
    assert "--repeat needs --record" in capsys.readouterr().err


def test_cmd_eval_replays_committed_suite(home, tmp_path, capsys):
    report_path = tmp_path / "eval-report.json"
    args = SimpleNamespace(
        dir=str(EVALS_ROOT),
        agent=None,
        record=False,
        live=False,
        repeat=1,
        judge=False,
        json=str(report_path),
        update_baseline=False,
    )
    assert cli.cmd_eval(args) == 0
    assert "pass rate" in capsys.readouterr().out
    assert json.loads(report_path.read_text(encoding="utf-8"))["pass_rate"] > 0


def test_cmd_memory_search_prints_stats(home, capsys):
    assert cli.cmd_memory(SimpleNamespace(action="search", query=["q"], k=5)) == 0
    assert "chunks" in capsys.readouterr().err


def test_cmd_memory_index_without_kb_path_exits_2(home, capsys):
    assert cli.cmd_memory(SimpleNamespace(action="index", query=[])) == 2
    assert "set kb_path" in capsys.readouterr().err


def test_cmd_memory_stats_action(home):
    assert cli.cmd_memory(SimpleNamespace(action="stats", query=[])) == 0


def test_cmd_stats_lists_providers_and_runs(home, capsys):
    assert cli.cmd_stats(SimpleNamespace()) == 0
    out = capsys.readouterr().out
    assert "provider" in out and "recent runs:" in out


def test_cmd_watch_indexes_configured_vault(home, capsys):
    vault = home / "vault"
    vault.mkdir()
    (vault / "note.md").write_text("# note\nhello", encoding="utf-8")
    (home / "config.toml").write_text(
        f'github = false\nkb_path = "{vault.as_posix()}"\n', encoding="utf-8"
    )
    assert cli.cmd_watch(SimpleNamespace(once=True)) == 0
    assert "alert(s)" in capsys.readouterr().out


def test_cmd_token_create_list_revoke(home, capsys):
    create = SimpleNamespace(
        token_cmd="create", sub="local", name="ci", scopes="read,run", expires_days=None
    )
    assert cli.cmd_token(create) == 0
    token_id = capsys.readouterr().out.splitlines()[0].split()[1]

    assert cli.cmd_token(SimpleNamespace(token_cmd="list", sub=None)) == 0
    assert "ci" in capsys.readouterr().out

    assert cli.cmd_token(SimpleNamespace(token_cmd="revoke", id=token_id)) == 0
    assert f"revoked {token_id}" in capsys.readouterr().out

    assert cli.cmd_token(SimpleNamespace(token_cmd="revoke", id="missing")) == 1
    assert "no token missing" in capsys.readouterr().err

    assert cli.cmd_token(SimpleNamespace(token_cmd="other")) == 2


def test_cmd_token_rejects_unknown_scope(home, capsys):
    args = SimpleNamespace(
        token_cmd="create", sub="local", name="ci", scopes="bogus", expires_days=1
    )
    assert cli.cmd_token(args) == 2
    assert "unknown scopes" in capsys.readouterr().err


# --- common.py ---------------------------------------------------------------------


def test_standup_text_helper_with_and_without_store(home, monkeypatch):
    from foreman.commands import common

    monkeypatch.setattr(common, "connectors", SimpleNamespace(gather=lambda conns, since: ([], {})))
    monkeypatch.setattr(
        common, "standup", SimpleNamespace(write=lambda events, gw, use_llm: ("text", "plain"))
    )
    cfg = config.load()
    with Store(home / "foreman.db") as store:
        gw = Gateway(store)
        assert cli._standup_text(cfg, gw, [], 1, False) == ("text", "plain", {})
        assert cli._standup_text(cfg, gw, [], 1, False, store) == ("text", "plain", {})


def test_tools_helper_adds_memory_only_when_indexed(home, monkeypatch):
    from foreman.commands import common

    class FakeMemory:
        def __init__(self, chunks):
            self.chunks = chunks

        def stats(self):
            return {"chunks": self.chunks}

        def tool(self):
            return Tool("memory_search", "", {}, lambda **kw: "")

    monkeypatch.setattr(common, "connectors", SimpleNamespace(all_tools=lambda conns: []))
    monkeypatch.setattr(common, "_memory", lambda store: FakeMemory(0))
    with Store(home / "foreman.db") as store:
        assert cli._tools(store, []) == []
        monkeypatch.setattr(common, "_memory", lambda store: FakeMemory(3))
        assert [t.name for t in cli._tools(store, [])] == ["memory_search"]


def test_print_result_ok_failed_and_waiting(capsys):
    done = SimpleNamespace(
        trace=[{"tool": "search", "args": {"q": "x"}}],
        answer="answer",
        status=DONE,
        ok=True,
        run_id="r1",
    )
    assert cli._print_result(done) == 0
    captured = capsys.readouterr()
    assert "answer" in captured.out and "[run r1: done]" in captured.err

    failed = SimpleNamespace(trace=[], answer="bad", status=FAILED, ok=False, run_id="r2")
    assert cli._print_result(failed) == 1

    waiting = SimpleNamespace(trace=[], answer="wait", status=WAITING, ok=False, run_id="r3")
    assert cli._print_result(waiting) == 0
    assert "foreman approvals" in capsys.readouterr().err


def test_yes_refused_respects_env(monkeypatch, capsys):
    monkeypatch.delenv("FOREMAN_ALLOW_AUTO_APPROVE", raising=False)
    assert cli._yes_refused(SimpleNamespace(yes=False)) is False
    assert cli._yes_refused(SimpleNamespace(yes=True)) is True
    assert "FOREMAN_ALLOW_AUTO_APPROVE=1" in capsys.readouterr().err
    monkeypatch.setenv("FOREMAN_ALLOW_AUTO_APPROVE", "1")
    assert cli._yes_refused(SimpleNamespace(yes=True)) is False


def test_ask_approval_reads_stdin(monkeypatch, capsys):
    tool = Tool("gh_pr_comment", "comment", {}, lambda **kw: "")
    monkeypatch.setattr("builtins.input", lambda prompt="": "Y")
    assert cli._ask_approval(tool, {"body": "x"}) is True
    monkeypatch.setattr("builtins.input", lambda prompt="": "n")
    assert cli._ask_approval(tool, {"body": "x"}) is False
    assert "gh_pr_comment" in capsys.readouterr().out


def test_print_plan_renders_child_agent_trace(home, capsys):
    with Store(home / "foreman.db") as store:
        rt = Runtime(store.db)
        child = rt.create("ask", "child input")
        rt.execute(child, lambda ctx: "child output")
        rid = rt.create("plan", "goal")
        now = rt.clock()
        rt.db.execute(
            "INSERT INTO steps (run_id,seq,kind,name,input,status,output,started,finished) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            (child, 0, "tool", "search", "{}", "done", json.dumps("hit"), now, now),
        )
        rt.db.execute(
            "INSERT INTO steps (run_id,seq,kind,name,input,status,output,started,finished) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            (rid, 0, "agent", "specialist", json.dumps({"child": child}), "done", None, now, now),
        )
        rt.db.commit()
        cli._print_plan(rt, rid)
    err = capsys.readouterr().err
    assert f"(run {child})" in err and "search" in err


def test_start_dashboard_prints_url_and_warns(home, monkeypatch, capsys):
    from foreman import auth, dashboard

    class FakeApp:
        oidc = None

    class FakeHTTPD:
        server_address = ("127.0.0.1", 9999)

    monkeypatch.setattr(dashboard, "App", lambda *a, **k: FakeApp())
    monkeypatch.setattr(dashboard, "serve", lambda app, port, bind: FakeHTTPD())
    monkeypatch.setattr(auth, "OIDC", SimpleNamespace(from_env=lambda cfg: None))
    cfg = config.load()

    app, _httpd, url = cli._start_dashboard(cfg, None, bind="0.0.0.0", port=1)
    captured = capsys.readouterr()
    assert app is not None and url == "http://127.0.0.1:9999/"
    assert "warning: listening on 0.0.0.0" in captured.err

    cli._start_dashboard(cfg, None, bind="127.0.0.1", port=1)
    assert "warning" not in capsys.readouterr().err

    oidc = SimpleNamespace(issuer="https://issuer.example")
    monkeypatch.setattr(dashboard, "App", lambda *a, **k: SimpleNamespace(oidc=oidc))
    cli._start_dashboard(cfg, None, bind="127.0.0.1", port=1)
    assert "OIDC login via https://issuer.example" in capsys.readouterr().err
