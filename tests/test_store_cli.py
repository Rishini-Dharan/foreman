import time

import pytest

from foreman import cli, config
from foreman.store import Store

# --- store -------------------------------------------------------------------------


def test_cache_respects_ttl(monkeypatch):
    s = Store()
    s.cache_put("k", {"content": "v"})
    assert s.cache_get("k", ttl_s=60) == {"content": "v"}
    real = time.time()
    monkeypatch.setattr(time, "time", lambda: real + 120)
    assert s.cache_get("k", ttl_s=60) is None


def test_alert_dedupe_is_first_write_wins():
    s = Store()
    assert s.alert_is_new("a", "t") is True
    assert s.alert_is_new("a", "t") is False


def test_store_persists_to_disk(tmp_path):
    p = tmp_path / "sub" / "f.db"
    Store(p).log_run("standup", "in", "out", [], True)
    assert Store(p).recent_runs()[0][2] == "standup"


# --- config ------------------------------------------------------------------------


def test_config_loads_known_keys_only(tmp_path):
    f = tmp_path / "c.toml"
    f.write_text('repos = ["a"]\nreview_wait_hours = 2\nbogus = 1\n', encoding="utf-8")
    cfg = config.load(f)
    assert cfg.repos == ["a"] and cfg.review_wait_hours == 2 and not hasattr(cfg, "bogus")


def test_config_defaults_when_missing(tmp_path):
    assert config.load(tmp_path / "none.toml").standup_at == "09:30"


# --- cli (isolated home, no keys, no network) -------------------------------------


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("FOREMAN_HOME", str(tmp_path))
    for k in (
        "GROQ_API_KEY",
        "OPENROUTER_API_KEY",
        "OPENAI_API_KEY",
        "JIRA_BASE_URL",
        "JIRA_EMAIL",
        "JIRA_API_TOKEN",
    ):
        monkeypatch.delenv(k, raising=False)
    (tmp_path / "config.toml").write_text("github = false\n", encoding="utf-8")
    return tmp_path


def test_cli_connectors(home, capsys):
    assert cli.main(["connectors"]) == 0
    out = capsys.readouterr().out
    assert "off  git" in out and "none (plain mode)" in out


def test_cli_standup_plain_and_logged(home, capsys):
    assert cli.main(["standup", "--no-llm", "--days", "1"]) == 0
    assert "**Yesterday**" in capsys.readouterr().out
    assert cli.main(["stats"]) == 0
    assert "standup" in capsys.readouterr().out


def test_cli_ask_without_keys_exits_2(home, capsys):
    assert cli.main(["ask", "hello"]) == 2
    assert "no LLM key" in capsys.readouterr().err


def test_cli_watch_once(home, capsys):
    assert cli.main(["watch", "--once"]) == 0
    assert "alert(s)" in capsys.readouterr().out


def test_cli_runs_show_approvals_decide_confirm(home, capsys):
    from foreman.runtime import Runtime
    from foreman.store import Store as S

    with S(home / "foreman.db") as s:
        rt = Runtime(s.db)
        rid = rt.create("ask", "post a comment")
        rt.execute(rid, lambda ctx: "yes" if ctx.approval("gh_pr_comment", {"body": "x"}) else "no")
    assert cli.main(["runs"]) == 0 and "waiting_approval" in capsys.readouterr().out
    assert cli.main(["approvals"]) == 0 and "gh_pr_comment" in capsys.readouterr().out
    assert cli.main(["deny", "1"]) == 0 and "denied #1" in capsys.readouterr().out
    assert cli.main(["approvals"]) == 0 and "no pending" in capsys.readouterr().out
    assert cli.main(["show", rid]) == 0 and "post a comment" in capsys.readouterr().out
    assert cli.main(["confirm", rid, "no"]) == 0 and "resume" in capsys.readouterr().out
