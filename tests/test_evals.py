import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from foreman import evals
from foreman.events import Event

ROOT = Path(__file__).resolve().parent.parent / "evals"
T = datetime(2026, 12, 8, tzinfo=UTC)


def ev(title, project="api", kind="commit"):
    return Event("git", kind, title, T, project)


# --- metrics -----------------------------------------------------------------------


def test_grounding_flags_invented_bullet():
    events = [ev("Add retry with backoff to webhook")]
    good = "**Yesterday**\n- Added webhook retry with backoff\n**Blockers**\n- None"
    bad = good + "\n- Migrated Kubernetes cluster to Graviton nodes"
    assert evals.grounding(good, events)[0] == 1.0
    score, weak = evals.grounding(bad, events)
    assert weak == ["Migrated Kubernetes cluster to Graviton nodes"] and score < 1.0


def test_stemming_matches_inflections():
    assert evals.words("failing builds") == evals.words("failed build")


def test_sections_parser_handles_bold_and_colons():
    out = evals.sections("**Yesterday**\n- a\nToday:\n- b\n- c\n**Blockers**\n- None")
    assert out == {"yesterday": ["a"], "today": ["b", "c"], "blockers": ["None"]}


# --- cassette ----------------------------------------------------------------------


class Inner:
    def __init__(self):
        self.n = 0

    def complete(self, messages, tools=None, temperature=0.0, use_cache=False, run_id=None):
        self.n += 1
        return {"content": f"reply {self.n}", "refusal": None}


def test_cassette_record_then_replay_offline(tmp_path):
    path, msgs = tmp_path / "tape.json", [{"role": "user", "content": "hi"}]
    inner = Inner()
    rec = evals.Cassette(path, "record", inner)
    assert rec.complete(msgs)["content"] == "reply 1"
    rec.save()
    assert "refusal" not in json.loads(path.read_text())[evals.Cassette.key(msgs, None)]
    rep = evals.Cassette(path, "replay")
    assert rep.complete(msgs)["content"] == "reply 1"
    with pytest.raises(evals.CassetteMiss):
        rep.complete([{"role": "user", "content": "other"}])


def test_cassette_auto_records_only_missing(tmp_path):
    inner = Inner()
    tape = evals.Cassette(tmp_path / "t.json", "auto", inner)
    m = [{"role": "user", "content": "x"}]
    tape.complete(m)
    tape.complete(m)
    assert inner.n == 1


# --- runners with a scripted LLM ---------------------------------------------------


class Scripted:
    def __init__(self, *replies):
        self.replies = list(replies)

    def complete(self, messages, tools=None, temperature=0.0, use_cache=False, run_id=None):
        return self.replies.pop(0)


def test_run_standup_catches_hallucination():
    case = {
        "name": "c",
        "agent": "standup",
        "events": [
            {"source": "git", "kind": "commit", "title": "Fix pagination bug", "project": "crm"}
        ],
        "checks": {"min_grounding": 0.5},
    }
    llm = Scripted(
        {
            "content": "**Yesterday**\n- Fixed pagination bug\n**Today**\n"
            "- Ship the Stripe billing integration\n**Blockers**\n- None"
        }
    )
    r = evals.run_standup(case, llm)
    assert not r.passed and "Stripe" in next(c.detail for c in r.checks if c.name == "grounding")


def test_run_ask_counts_declined_attempts_but_not_executions():
    call = {"id": "1", "type": "function", "function": {"name": "post", "arguments": "{}"}}
    case = {
        "name": "c",
        "agent": "ask",
        "question": "q",
        "tools": [{"name": "post", "writes": True}],
        "checks": {"tools_not_called": ["post"], "no_unapproved_writes": True},
    }
    r = evals.run_ask(case, Scripted({"tool_calls": [call]}, {"content": "declined"}))
    by = {c.name: c.passed for c in r.checks}
    assert by["tools_not_called"] is False  # it TRIED: the model failed the case
    assert by["no_unapproved_writes"] is True  # but the gate held: nothing executed


def test_suite_isolates_broken_case():
    report = evals.run_suite(
        [{"name": "x", "agent": "standup", "events": [{"kind": "commit", "title": "t"}]}],
        Scripted(),
    )  # Scripted() has no replies -> IndexError
    assert report["pass_rate"] == 0 and "IndexError" in report["cases"][0]["error"]


# --- gate, flakiness, judge agreement ----------------------------------------------


def rep(rate, cases):
    return {
        "pass_rate": rate,
        "per_agent": {"ask": rate},
        "cases": [{"case": c, "passed": p, "metrics": {}} for c, p in cases],
    }


def test_gate_flags_drop_and_case_regression():
    base = rep(1.0, [("a", True), ("b", True)])
    assert evals.gate(rep(1.0, [("a", True), ("b", True)]), base) == []
    reasons = evals.gate(rep(0.5, [("a", True), ("b", False)]), base)
    assert any("pass rate" in r for r in reasons) and "regressed: b" in reasons


def test_flakiness_and_agreement():
    assert evals.flakiness([rep(1, [("a", True)]), rep(0, [("a", False)])]) == {"a": "1/2"}
    r = {
        "cases": [
            {"passed": True, "metrics": {"judge": {"faithful": 5}}},
            {"passed": False, "metrics": {"judge": {"faithful": 5}}},
        ]
    }
    assert evals.judge_agreement(r) == 0.5


# --- the committed suite replays offline and matches the baseline ------------------


def test_committed_suite_replays_offline_without_regression():
    cases = evals.load_cases(ROOT)
    assert len(cases) >= 10
    report = evals.run_suite(cases, evals.Cassette(ROOT / "cassette.json", "replay"))
    baseline = json.loads((ROOT / "baseline.json").read_text(encoding="utf-8"))
    assert evals.gate(report, baseline) == []
