import os
import sqlite3
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from foreman.runtime import QUEUED, Runtime
from foreman.worker import drain, serve, _run_guarded
import foreman.worker as worker_mod

REPO = Path(__file__).resolve().parent.parent


def rt_file(tmp_path):
    return Runtime(sqlite3.connect(str(tmp_path / "f.db")))


def enqueue_queued(rt, agent="ask", input="q"):
    rid = rt.create(agent, input, queued=True)
    rt.enqueue(rid)
    return rid


# --- queue semantics -----------------------------------------------------------------

def test_enqueue_claim_fifo_and_complete(tmp_path):
    rt = rt_file(tmp_path)
    a = enqueue_queued(rt, input="first")
    b = enqueue_queued(rt, input="second")
    assert rt.get(a).status == QUEUED and rt.queue_depth() == 2
    assert rt.claim_next("w1") == a                       # oldest first
    assert rt.claim_next("w2") == b
    assert rt.claim_next("w3") is None                    # both claimed, nothing pending
    rt.complete_queue(a)
    rt.complete_queue(b)
    assert rt.queue_depth() == 0 and rt.queue_list() == []


def test_claim_hides_from_other_worker_until_reclaimed(tmp_path):
    rt = rt_file(tmp_path)
    rid = enqueue_queued(rt)
    assert rt.claim_next("worker-1") == rid
    assert rt.claim_next("worker-2") is None              # claimed: invisible to others
    # worker-1 "crashed": its claim ages past the reclaim timeout
    rt.db.execute("UPDATE run_queue SET claimed_at=? WHERE run_id=?",
                  (rt.clock() - 120, rid))
    rt.db.commit()
    assert rt.claim_next("worker-2", timeout=60) == rid   # reclaimed
    assert rt.claim_next("worker-3", timeout=60) is None


def test_enqueue_is_idempotent(tmp_path):
    rt = rt_file(tmp_path)
    rid = enqueue_queued(rt)
    rt.enqueue(rid)
    assert rt.queue_depth() == 1


# --- drain / serve ---------------------------------------------------------------------

def test_drain_executes_in_order_and_survives_a_failure(tmp_path):
    db = tmp_path / "f.db"
    rt = Runtime(sqlite3.connect(str(db)))
    rids = [enqueue_queued(rt, input=str(i)) for i in range(3)]
    rt.db.close()
    seen = []

    def run_one(rid):
        seen.append(rid)
        if rid == rids[1]:
            raise RuntimeError("boom")
        return "done"

    assert drain(db, run_one, worker_id="w-test") == 3
    assert seen == rids                                   # FIFO, failure did not stop the drain
    assert Runtime(sqlite3.connect(str(db))).queue_depth() == 0


def test_drain_keeps_draining_when_dequeue_fails(tmp_path):
    db = tmp_path / "f.db"
    rt = Runtime(sqlite3.connect(str(db)))
    rids = [enqueue_queued(rt, input=str(i)) for i in range(2)]
    rt.db.close()

    orig = Runtime.complete_queue
    calls = {"n": 0}

    def boom(self, rid):
        calls["n"] += 1
        raise sqlite3.OperationalError("database is locked")

    Runtime.complete_queue = boom
    try:
        seen = []
        n = drain(db, lambda rid: seen.append(rid), worker_id="w-test")
    finally:
        Runtime.complete_queue = orig
    assert n == 2 and seen == rids                        # both runs taken
    assert calls["n"] == 2                                # dequeue attempted for each
    # the failed dequeue must not abort the drain: both runs stay claimed
    assert Runtime(sqlite3.connect(str(db))).queue_depth() == 2


def test_run_guarded_does_not_escape_a_failed_db_connect(tmp_path):
    db = tmp_path / "f.db"
    Runtime(sqlite3.connect(str(db))).db.close()          # file exists

    orig = worker_mod._connect

    def boom(db_path):
        raise sqlite3.OperationalError("unable to open database file")

    worker_mod._connect = boom
    try:
        # must not raise: the run stays claimed and the reclaim timeout handles it
        _run_guarded(db, "run-1", lambda rid: None)
    finally:
        worker_mod._connect = orig


def test_serve_once_with_concurrency(tmp_path):
    db = tmp_path / "f.db"
    rt = Runtime(sqlite3.connect(str(db)))
    rids = [enqueue_queued(rt, input=str(i)) for i in range(4)]
    rt.db.close()
    lock = threading.Lock()
    active = {"n": 0, "max": 0}
    done = []

    def run_one(rid):
        with lock:
            active["n"] += 1
            active["max"] = max(active["max"], active["n"])
        time.sleep(0.2)
        with lock:
            active["n"] -= 1
            done.append(rid)
        return "done"

    assert serve(db, run_one, concurrency=2, once=True, worker_id="w-test") == 4
    assert sorted(done) == sorted(rids)
    assert active["max"] >= 2                             # jobs really overlapped
    assert Runtime(sqlite3.connect(str(db))).queue_depth() == 0


# --- end to end: real CLI enqueue -> worker -------------------------------------------

def test_cli_ask_queue_then_worker_once(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    (home / "config.toml").write_text("github = false\n", encoding="utf-8")
    env = {**os.environ, "FOREMAN_HOME": str(home), "OPENROUTER_API_KEY": "",
           "GROQ_API_KEY": "", "OPENAI_API_KEY": "", "PYTHONIOENCODING": "utf-8"}

    def run_cli(*args):
        return subprocess.run([sys.executable, "-m", "foreman.cli", *args], cwd=str(REPO),
                              env=env, capture_output=True, text=True, encoding="utf-8",
                              timeout=60)

    q = run_cli("ask", "hello worker", "--queue")
    assert q.returncode == 0, q.stderr
    rid = q.stdout.strip()
    assert rid and "\n" not in rid                        # stdout is just the run id

    listing = run_cli("queue")
    assert rid in listing.stdout and "queued" in listing.stdout

    w = run_cli("worker", "--once")
    assert w.returncode == 0, w.stderr
    assert "processed 1" in w.stderr

    assert "queue empty" in run_cli("queue").stdout
    show = run_cli("show", rid)
    # No LLM key in this env: the worker took the run and execution failed journaled,
    # which is exactly the handoff being proven (queued -> claimed -> executed).
    assert "failed" in show.stdout.splitlines()[0]
