"""foreman_run_result, prune, webhook alerts and faster vector search."""

import json
import math
import random
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from types import SimpleNamespace

import pytest

from foreman import cli, config, memory, proactive
from foreman.events import Tool
from foreman.maintenance import prune
from foreman.mcp_server import Server, tool_body
from foreman.policy import Policy
from foreman.runtime import Runtime
from foreman.store import Store

DAY = 86400


@pytest.fixture
def store():
    with Store() as s:
        yield s


# --- foreman_run_result --------------------------------------------------------------

EXTRA = {"foreman_x": ({"name": "foreman_x", "inputSchema": {"type": "object"}}, lambda a: "")}


def writer(fn=lambda: "posted"):
    return Tool("w", "Write.", {"type": "object"}, fn, writes=True)


def result_of(server, rid, owner=None):
    r = server.call("foreman_run_result", {"run_id": rid}, owner)
    return r["content"][0]["text"], r["isError"]


def start_write(store, tool, owner=None):
    rt = Runtime(store.db)
    server = Server([tool], rt, Policy(), EXTRA)
    text = server.call("w", {}, owner)["content"][0]["text"]
    rid = text.split("(run ")[1].split(")")[0]
    assert "foreman_run_result" in text  # the client learns how to follow up
    return server, rt, rid


def finish(rt, rid, tool):
    rt.execute(rid, tool_body(tool, {}, Policy()))


def test_client_can_follow_a_write_from_pending_to_result(store):
    tool = writer()
    server, rt, rid = start_write(store, tool)
    assert result_of(server, rid) == ("waiting_approval: approval #1 (w) is pending", False)
    rt.decide(1, True)
    text, error = result_of(server, rid)
    assert f"foreman resume {rid}" in text and not error
    finish(rt, rid, tool)
    assert result_of(server, rid) == ("done: posted", False)


def test_run_result_reports_a_failure(store):
    def boom():
        raise RuntimeError("502 from GitHub")

    tool = writer(boom)
    server, rt, rid = start_write(store, tool)
    rt.decide(1, True)
    finish(rt, rid, tool)
    assert result_of(server, rid) == ("failed: RuntimeError: 502 from GitHub", True)


def test_run_result_hides_other_users_runs(store):
    server, _, rid = start_write(store, writer(), owner="alice")
    assert "pending" in result_of(server, rid, "alice")[0]
    assert result_of(server, rid, "bob") == result_of(server, "nope", "bob")
    assert result_of(server, rid, "bob") == ("no such run", True)
    assert "pending" in result_of(server, rid)[0]  # the local user sees everything


def test_run_result_is_listed_as_read_only(store):
    listed = {t["name"]: t for t in Server([], Runtime(store.db), Policy(), EXTRA).list_tools()}
    assert listed["foreman_run_result"]["annotations"]["readOnlyHint"] is True
    assert listed["foreman_run_result"]["inputSchema"]["required"] == ["run_id"]


# --- prune ---------------------------------------------------------------------------


def seed(store, rid, status, age_days, now):
    rt = Runtime(store.db, clock=lambda: now - age_days * DAY)
    rt.create("ask", "q", rid=rid, owner="alice")
    store.db.execute(
        "INSERT INTO steps (run_id,seq,kind,name,input,status) VALUES (?,0,'llm','x','','done')",
        (rid,),
    )
    rt._set(rid, status)


def ids(store, table, col):
    return {r[0] for r in store.db.execute(f"SELECT {col} FROM {table}")}


def test_prune_removes_only_old_finished_runs(store):
    now = 1_000 * DAY
    for rid, status, age in [
        ("old", "done", 40),
        ("oldfail", "failed", 40),
        ("new", "done", 5),
        ("waiting", "waiting_approval", 400),
        ("crashed", "needs_attention", 400),
        ("plan", "done", 40),
        ("plan.0", "done", 40),
        ("live", "waiting_approval", 40),
        ("live.0", "done", 40),
    ]:
        seed(store, rid, status, age, now)
    kept = {"new", "waiting", "crashed", "live", "live.0"}
    assert prune(store.db, 30, now=now, dry_run=True)["runs"] == 4
    assert len(ids(store, "runs2", "id")) == 9  # a dry run deletes nothing
    assert prune(store.db, 30, now=now)["runs"] == 4
    assert ids(store, "runs2", "id") == kept
    assert ids(store, "steps", "run_id") == ids(store, "run_owners", "run_id") == kept


def test_prune_clears_stale_cache_and_keeps_costs(store):
    now = 1_000 * DAY
    for key, age in (("old", 40), ("new", 1)):
        store.db.execute("INSERT INTO cache VALUES (?,?,'{}')", (key, now - age * DAY))
    store.log_call(provider="p", ok=1, cost_usd=1.0)
    store.db.execute("UPDATE llm_calls SET ts=?", (now - 400 * DAY,))
    assert prune(store.db, 30, now=now)["cache"] == 1
    assert ids(store, "cache", "key") == {"new"}
    assert store.stats()[0][5] == 1.0


def test_prune_command(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("FOREMAN_HOME", str(tmp_path))
    with Store(config.load().db_target) as s:
        seed(s, "old", "done", 40, __import__("time").time())
    assert cli.main(["prune", "--days", "30", "--dry-run"]) == 0
    assert "would delete" in capsys.readouterr().out
    assert cli.main(["prune", "--days", "30"]) == 0
    assert "runs=1" in capsys.readouterr().out
    assert cli.main(["show", "old"]) == 1
    with pytest.raises(SystemExit):
        cli.main(["prune", "--days", "0"])


# --- webhook alerts ------------------------------------------------------------------


@pytest.fixture
def hook():
    got = []

    class H(BaseHTTPRequestHandler):
        def do_POST(self):
            got.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
            self.send_response(200)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *a):
            pass

    srv = HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield SimpleNamespace(url=f"http://127.0.0.1:{srv.server_address[1]}/SECRET", got=got)
    srv.shutdown()
    srv.server_close()


def test_webhook_gets_a_slack_message(hook):
    alert = proactive.Alert("k", "CI failing: <!channel> a & b", "acme/app", "https://x.example/1")
    assert proactive.notify_webhook(alert, hook.url)
    text = "CI failing: &lt;!channel&gt; a &amp; b\nacme/app\nhttps://x.example/1"
    assert hook.got == [{"text": text}]


def test_a_broken_webhook_neither_stops_the_watcher_nor_prints_its_secret(capsys):
    alert = proactive.Alert("k", "t")
    assert not proactive.notify_webhook(alert, "http://127.0.0.1:9/SECRET")
    assert not proactive.notify_webhook(alert, "file:///SECRET")
    out = capsys.readouterr()
    assert "webhook" in out.out + out.err and "SECRET" not in out.out + out.err


def test_watch_sends_alerts_to_the_webhook(tmp_path, monkeypatch, hook):
    monkeypatch.setenv("FOREMAN_HOME", str(tmp_path))
    monkeypatch.setenv("FOREMAN_NOTIFY_WEBHOOK", hook.url)
    monkeypatch.setattr(proactive, "notify_desktop", lambda a: None)
    monkeypatch.setattr(
        proactive, "tick", lambda *a: [a[-1](proactive.Alert("k", "Standup ready", "- did it"))]
    )
    (tmp_path / "config.toml").write_text("github = false\n", encoding="utf-8")
    assert cli.main(["watch", "--once"]) == 0
    assert hook.got == [{"text": "Standup ready\n- did it"}]


# --- vector search -------------------------------------------------------------------


def test_both_dot_products_agree():
    """math.sumprod needs Python 3.12; 3.11 uses the fallback."""
    a, b = ([random.uniform(-1, 1) for _ in range(1536)] for _ in range(2))
    want = math.fsum(x * y for x, y in zip(a, b, strict=True))
    assert memory._dot(a, b) == pytest.approx(want)
    assert memory._dot_fallback(a, b) == pytest.approx(want)
