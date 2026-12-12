import tomllib
from pathlib import Path

import pytest

from foreman.policy import ArgRule, load


def test_load_malformed_policy_raises(tmp_path: Path):
    p = tmp_path / "policy.toml"
    p.write_text("this is not = [toml", encoding="utf-8")
    with pytest.raises(tomllib.TOMLDecodeError):
        load(p)


def test_regex_pattern_too_long_rejected():
    with pytest.raises(ValueError):
        ArgRule(tool="*", key="cmd", pattern="a" * 300, decision="ask", kind="regex")


def test_nested_quantifier_rejected():
    with pytest.raises(ValueError):
        ArgRule(tool="*", key="cmd", pattern="(a+)+$", decision="ask", kind="regex")


def test_alternation_bomb_rejected():
    # Ambiguous alternation inside a repeated group can backtrack catastrophically.
    with pytest.raises(ValueError):
        ArgRule(tool="*", key="cmd", pattern="^(a|aa)+$", decision="ask", kind="regex")


def test_setup_policy_is_fail_closed_on_malformed_policy(monkeypatch, tmp_path: Path):
    # B5: malformed policy must not default open; _policy() must propagate the error.
    bad = tmp_path / "policy.toml"
    bad.write_text("this is not = [toml", encoding="utf-8")
    monkeypatch.setenv("FOREMAN_HOME", str(tmp_path))
    from foreman.commands.common import _policy

    with pytest.raises(tomllib.TOMLDecodeError):
        _policy()
