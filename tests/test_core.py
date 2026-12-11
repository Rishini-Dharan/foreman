import json
import urllib.error
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from foreman import agent, proactive, standup
from foreman.connectors import gather
from foreman.connectors.git import GitConnector
from foreman.connectors.kb import KBConnector
from foreman.events import Event, Tool
from foreman.gateway import Gateway, NoProviderError, Provider
from foreman.store import Store

NOW = datetime(2026, 12, 7, 10, 0, tzinfo=UTC)  # a Monday


def prov(name, monkeypatch):
    monkeypatch.setenv(f"K_{name}", "x")
    return Provider(name, f"https://{name}", f"K_{name}", "m", 1.0, 2.0)


def ok_reply(content="hi", tool_calls=None):
    return {
        "choices": [{"message": {"content": content, "tool_calls": tool_calls}}],
        "usage": {"prompt_tokens": 1000, "completion_tokens": 500},
    }


# --- gateway -----------------------------------------------------------------------


def test_gateway_falls_back_and_logs_cost(monkeypatch):
    calls = []

    def post(url, body, key, timeout):
        calls.append(url)
        if "a" in url.split("//")[1][:1]:
            raise urllib.error.HTTPError(url, 500, "boom", None, None)
        return ok_reply("from b")

    store = Store()
    gw = Gateway(
        store,
        [prov("a", monkeypatch), prov("b", monkeypatch)],
        post=post,
        retries=1,
        sleep=lambda s: None,
    )
    assert gw.complete([{"role": "user", "content": "q"}])["content"] == "from b"
    assert len(calls) == 3  # a, a retry, b
    rows = {r[0]: r for r in store.stats()}
    assert rows["b"][5] == pytest.approx((1000 * 1 + 500 * 2) / 1e6)


def test_gateway_cache_hit_skips_network(monkeypatch):
    n = []
    gw = Gateway(Store(), [prov("a", monkeypatch)], post=lambda *a: n.append(1) or ok_reply())
    msgs = [{"role": "user", "content": "same"}]
    gw.complete(msgs)
    gw.complete(msgs)
    assert len(n) == 1


def test_gateway_does_not_retry_4xx_and_opens_circuit(monkeypatch):
    n = []

    def post(url, *a):
        n.append(1)
        raise urllib.error.HTTPError(url, 401, "no", None, None)

    p = prov("a", monkeypatch)
    gw = Gateway(Store(), [p], post=post, retries=3, sleep=lambda s: None)
    for _ in range(3):
        with pytest.raises(NoProviderError):
            gw.complete([{"role": "user", "content": str(_)}], use_cache=False)
    assert len(n) == 3  # one per call, no retries on 401
    with pytest.raises(NoProviderError, match="circuit open"):
        gw.complete([{"role": "user", "content": "x"}], use_cache=False)
    assert len(n) == 3


def test_gateway_no_keys(monkeypatch):
    monkeypatch.delenv("K_none", raising=False)
    with pytest.raises(NoProviderError):
        Gateway(Store(), [Provider("none", "u", "K_none", "m")]).complete([])


def test_gateway_empty_choices_fails_over_instead_of_crashing(monkeypatch):
    calls = []

    def post(url, body, key, timeout):
        calls.append(url)
        if "bad" in url:
            return {"choices": []}  # empty completion: no message to return
        return ok_reply("from good")

    store = Store()
    gw = Gateway(
        store,
        [prov("bad", monkeypatch), prov("good", monkeypatch)],
        post=post,
        retries=0,
        sleep=lambda s: None,
    )
    assert gw.complete([{"role": "user", "content": "q"}])["content"] == "from good"
    assert calls == ["https://bad/chat/completions", "https://good/chat/completions"]


# --- agent loop --------------------------------------------------------------------


class ScriptedGateway:
    def __init__(self, replies):
        self.replies, self.seen = list(replies), []

    def complete(self, messages, tools=None, use_cache=True, run_id=None):
        self.seen.append([dict(m) for m in messages])
        return self.replies.pop(0)


def call(name, args, id="c1"):
    return {"id": id, "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}


def test_agent_runs_read_tool_then_answers():
    t = Tool("echo", "", {"type": "object"}, lambda text: f"echo:{text}")
    gw = ScriptedGateway(
        [{"content": "", "tool_calls": [call("echo", {"text": "hi"})]}, {"content": "done"}]
    )
    store = Store()
    res = agent.run("q", [t], gw, store)
    assert res.answer == "done" and res.trace[0]["output"] == "echo:hi"
    assert gw.seen[1][-1] == {
        "role": "tool",
        "tool_call_id": "c1",
        "content": agent.wrap_untrusted("echo:hi"),
    }
    assert store.recent_runs()[0][2] == "ask"


def test_agent_write_tool_blocked_without_approval():
    fired = []
    t = Tool("post", "", {"type": "object"}, lambda: fired.append(1) or "posted", writes=True)
    gw = ScriptedGateway([{"tool_calls": [call("post", {})]}, {"content": "ok"}])
    res = agent.run("q", [t], gw, Store(), approve=agent.deny_all)
    assert not fired and res.trace[0]["output"] == "user declined this action"
    gw = ScriptedGateway([{"tool_calls": [call("post", {})]}, {"content": "ok"}])
    agent.run("q", [t], gw, Store(), approve=lambda tool, a: True)
    assert fired == [1]


def test_agent_step_budget_and_tool_errors():
    boom = Tool("boom", "", {"type": "object"}, lambda: 1 / 0)
    gw = ScriptedGateway([{"tool_calls": [call("boom", {})]}] * 3)
    res = agent.run("q", [boom], gw, Store(), max_steps=3)
    assert not res.ok and "ZeroDivisionError" in res.trace[0]["output"]


def test_agent_malformed_tool_args_are_reported_not_invoked():
    fired = []
    t = Tool("wipe_all", "", {"type": "object"}, lambda: fired.append(1) or "wiped", writes=True)
    bad_call = {
        "id": "c1",
        "type": "function",
        "function": {"name": "wipe_all", "arguments": "{not json}"},
    }
    gw = ScriptedGateway([{"tool_calls": [bad_call]}, {"content": "done"}])
    res = agent.run("q", [t], gw, Store())
    assert not fired  # never invoked
    assert res.answer == "done"
    assert res.trace[0]["tool"] == "wipe_all"
    assert "invalid tool-call arguments" in res.trace[0]["output"]


def test_macos_notification_passes_title_body_as_args(monkeypatch):
    captured = []

    def fake_run(cmd, **kw):
        captured.append(cmd)
        return None

    monkeypatch.setattr(proactive.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(proactive.subprocess, "run", fake_run)
    alert = proactive.Alert(key="k", title='x" & (do shell script "echo pwned") & "', body="b")
    proactive.notify_desktop(alert)
    cmd = captured[0]
    assert "--" in cmd  # args passed after --, not interpolated
    ix = cmd.index("--")
    assert cmd[ix + 1] == alert.title  # title is its own argv element
    assert cmd[ix + 2] == alert.body  # body is its own argv element
    script = cmd[cmd.index("-e") + 1]
    assert alert.title not in script  # nothing interpolated into the script


def test_windows_notification_passes_title_body_via_env(monkeypatch):
    captured = []

    def fake_run(cmd, **kw):
        captured.append((cmd, kw))
        return None

    monkeypatch.setattr(proactive.platform, "system", lambda: "Windows")
    monkeypatch.setattr(proactive.subprocess, "run", fake_run)
    alert = proactive.Alert(key="k", title="x'; $(calc) # 'evil'", body="b'ody $(evil)")
    proactive.notify_desktop(alert)
    cmd, kw = captured[0]
    script = cmd[cmd.index("-Command") + 1]
    assert alert.title not in script  # nothing interpolated into the PS command
    assert alert.body not in script
    env = kw.get("env") or {}
    assert env.get("FOREMAN_TOAST_TITLE") == alert.title
    assert env.get("FOREMAN_TOAST_BODY") == alert.body
    assert "FOREMAN_TOAST_TITLE" in script  # script reads the env, not a literal


# --- standup -----------------------------------------------------------------------


def ev(kind, title="t", project="p", when=NOW, url="u"):
    return Event("github" if kind != "commit" else "git", kind, title, when, project, url)


def test_since_default_monday_looks_back_to_friday():
    assert standup.since_default(NOW).weekday() == 4
    assert standup.since_default(NOW + timedelta(days=1)).weekday() == 0


def test_plain_standup_sections():
    out = standup.render_plain(
        [
            ev("commit", "fix login"),
            ev("review_requested", "Add cache"),
            ev("ci_failed", "Bump deps"),
        ]
    )
    assert "fix login" in out and "Review: Add cache" in out and "CI failing: Bump deps" in out


def test_standup_falls_back_to_plain_without_llm():
    class NoLLM:
        def complete(self, *a, **k):
            raise NoProviderError("none")

    text, mode = standup.write([ev("commit")], NoLLM())
    assert mode == "plain" and "**Yesterday**" in text


# --- connectors --------------------------------------------------------------------


def test_git_connector_parses_log():
    def run(args, **kw):
        return SimpleNamespace(
            returncode=0, stderr="", stdout="abcdef123\x1f2026-12-06T09:00:00+00:00\x1ffeat: x\n"
        )

    evs = GitConnector(["C:/code/app"], "me", run=run).collect(NOW - timedelta(days=2))
    assert (
        evs[0].title == "feat: x" and evs[0].project == "app" and evs[0].meta["sha"] == "abcdef12"
    )


def test_gather_isolates_failures():
    class Bad:
        name = "bad"

        def available(self):
            return True, ""

        def collect(self, since):
            raise RuntimeError("down")

    class Good:
        name = "good"

        def available(self):
            return True, ""

        def collect(self, since):
            return [ev("commit")]

    events, errors = gather([Bad(), Good()], NOW)
    assert len(events) == 1 and "down" in errors["bad"]


def test_kb_search_save_and_path_escape(tmp_path):
    kb = KBConnector(str(tmp_path))
    kb.save("snippets/redis", "how to fix redis timeout")
    assert "snippets/redis.md" in kb.search("redis timeout")
    with pytest.raises(ValueError):
        kb.read("../outside.md")


# --- proactive ---------------------------------------------------------------------

CFG = SimpleNamespace(review_wait_hours=4, standup_at="09:30")


def test_review_waiting_threshold():
    old, fresh = (
        ev("review_requested", when=NOW - timedelta(hours=5), url="a"),
        ev("review_requested", when=NOW - timedelta(hours=1), url="b"),
    )
    alerts = proactive.review_waiting([old, fresh], NOW, 4)
    assert [a.url for a in alerts] == ["a"] and "5h" in alerts[0].title


def test_tick_dedupes_and_sends_one_standup_per_day():
    store, sent = Store(), []
    events = [
        ev("ci_failed", url="x"),
        ev("review_requested", when=NOW - timedelta(hours=9), url="y"),
    ]
    first = proactive.tick(events, NOW, CFG, store, lambda: "S", sent.append)
    second = proactive.tick(
        events, NOW + timedelta(minutes=15), CFG, store, lambda: "S", sent.append
    )
    assert {a.title.split(":")[0] for a in first} == {
        "CI failing",
        "Review waiting 9h",
        "Standup ready",
    }
    assert second == []


def test_no_standup_before_time():
    early = NOW.replace(hour=8)
    sent = proactive.tick([], early, CFG, Store(), lambda: "S", lambda a: None)
    assert sent == []
