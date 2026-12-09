"""CLI hardening: --yes env guard (M6) and clipboard subprocess form (L6)."""

from types import SimpleNamespace

import pytest

from foreman import cli


def test_yes_requires_allow_auto_approve_env(monkeypatch):
    monkeypatch.delenv("FOREMAN_ALLOW_AUTO_APPROVE", raising=False)
    assert cli._auto_approve_allowed() is False
    monkeypatch.setenv("FOREMAN_ALLOW_AUTO_APPROVE", "0")
    assert cli._auto_approve_allowed() is False
    monkeypatch.setenv("FOREMAN_ALLOW_AUTO_APPROVE", "1")
    assert cli._auto_approve_allowed() is True


def test_ask_yes_without_env_refuses_before_setup(monkeypatch):
    monkeypatch.delenv("FOREMAN_ALLOW_AUTO_APPROVE", raising=False)
    args = SimpleNamespace(yes=True, queue=False, detach=False, question="q")
    assert cli.cmd_ask(args) == 2          # refused: no DB/LLM work happens


def test_do_yes_without_env_refuses_before_setup(monkeypatch):
    monkeypatch.delenv("FOREMAN_ALLOW_AUTO_APPROVE", raising=False)
    args = SimpleNamespace(yes=True, queue=False, detach=False, goal="g",
                           file=None, agent=None)
    assert cli.cmd_do(args) == 2


def test_clipboard_uses_argv_list_without_shell(monkeypatch):
    captured = []

    def fake_run(cmd, **kw):
        captured.append((cmd, kw))
        return None

    monkeypatch.setattr(cli.subprocess, "run", fake_run)
    assert cli._copy_to_clipboard("hello standup") is True
    cmd, kw = captured[0]
    assert isinstance(cmd, list) and len(cmd) == 1
    assert kw.get("shell") in (None, False)
    assert kw.get("input") == b"hello standup"


def test_clipboard_missing_command_is_not_fatal(monkeypatch):
    def boom(*a, **k):
        raise FileNotFoundError("pbcopy")

    monkeypatch.setattr(cli.subprocess, "run", boom)
    assert cli._copy_to_clipboard("x") is False
