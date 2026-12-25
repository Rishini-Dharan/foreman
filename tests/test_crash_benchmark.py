"""bench/crash.py on a few kills: the README's crash numbers must stay reproducible."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest


@pytest.fixture(scope="module")
def crash():
    path = Path(__file__).resolve().parents[1] / "bench" / "crash.py"
    spec = importlib.util.spec_from_file_location("bench_crash", path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def test_random_kills_never_duplicate_or_lose_a_message(crash):
    results = crash.run(12, strategies=("foreman",), seed=3, jobs=3)
    assert len(results) >= 6  # most kills landed while the task was running
    bad = [r for r in results if r["duplicates"] or r["missing"] or not r["finished"]]
    assert bad == []


def test_the_benchmark_sees_duplicates_when_there_are_some(crash, tmp_path):
    # Killed after the first message: starting over must send that message again.
    result = crash.trial("restart", 0.2, tmp_path)
    assert result["finished"] and result["duplicates"] >= 1
    assert "| restart | 1 | 1 | 1 (100%) |" in crash.report([result])
