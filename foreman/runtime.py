"""Durable runs: a journal of numbered steps, replayed on resume.

Every non-deterministic thing an agent does (LLM call, tool call, approval) goes through
`ctx.step(...)`. The first time, it executes and the result is journaled. On resume the
agent code runs again from the top, and journaled steps return their recorded result
instead of executing, so the run continues exactly where it stopped.

Side effects are at-most-once: a write step is marked `started` before it executes. If a
crash leaves it `started` without a result, resume will not re-run it; the run stops with
status `needs_attention` for a human to confirm what happened.
"""

from __future__ import annotations

import json
import sqlite3
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

SCHEMA = """
CREATE TABLE IF NOT EXISTS runs2 (
  id TEXT PRIMARY KEY, agent TEXT, input TEXT, status TEXT,
  output TEXT, error TEXT, created REAL, updated REAL);
CREATE TABLE IF NOT EXISTS steps (
  run_id TEXT, seq INTEGER, kind TEXT, name TEXT, input TEXT,
  status TEXT, output TEXT, started REAL, finished REAL,
  PRIMARY KEY (run_id, seq));
CREATE TABLE IF NOT EXISTS approvals (
  id INTEGER PRIMARY KEY, run_id TEXT, seq INTEGER, tool TEXT, args TEXT,
  status TEXT, created REAL, decided REAL, UNIQUE (run_id, seq));
CREATE TABLE IF NOT EXISTS run_leases (
  run_id TEXT PRIMARY KEY, owner_id TEXT, acquired_at REAL, expires_at REAL);
CREATE TABLE IF NOT EXISTS run_queue (
  run_id TEXT PRIMARY KEY, status TEXT, enqueued_at REAL,
  claimed_at REAL, claimed_by TEXT);
CREATE TABLE IF NOT EXISTS run_owners (
  run_id TEXT PRIMARY KEY, owner TEXT);
"""

# run statuses
RUNNING, WAITING, DONE, FAILED, ATTENTION, QUEUED = (
    "running", "waiting_approval", "done", "failed", "needs_attention", "queued")
# finished runs: a waiter returns their result instead of executing them again
TERMINAL = (DONE, FAILED, ATTENTION)


class Suspend(Exception):
    """Raised inside an agent to stop the run without failing it (e.g. awaiting approval)."""

    def __init__(self, status: str, reason: str):
        super().__init__(reason)
        self.status, self.reason = status, reason


class Mismatch(RuntimeError):
    """Replay diverged from the journal: agent code or inputs changed between attempts."""


@dataclass
class RunInfo:
    id: str
    agent: str
    input: str
    status: str
    output: str | None
    error: str | None
    created: float
    updated: float


class Runtime:
    BUSY_TIMEOUT_MS = 5000   # a write waits for a transient lock instead of failing

    def __init__(self, db: sqlite3.Connection, clock: Callable[[], float] = time.time,
                 busy_timeout: int = BUSY_TIMEOUT_MS):
        self.db, self.clock = db, clock
        # WAL mode keeps readers off the writer; the busy timeout absorbs the brief
        # lock a background resume holds, so an approve/complete does not fail at once.
        self.db.execute("PRAGMA journal_mode = WAL")
        self.db.execute(f"PRAGMA busy_timeout = {int(busy_timeout)}")
        self.busy_timeout = busy_timeout
        try:
            self.db.executescript(SCHEMA)
        except sqlite3.OperationalError:
            # Another connection is initializing the schema; tables already exist
            pass

    # --- runs ------------------------------------------------------------------------
    def create(self, agent: str, input: str, rid: str | None = None,
               queued: bool = False, owner: str | None = None) -> str:
        """New run. `rid` lets a parent give children deterministic ids (<parent>.<n>).
        `queued=True` creates it in QUEUED status (for `enqueue` + a worker to pick up).
        `owner` binds the run to an authenticated user (None = local, unowned)."""
        rid = rid or uuid.uuid4().hex[:10]
        now = self.clock()
        self.db.execute("INSERT INTO runs2 VALUES (?,?,?,?,?,?,?,?)",
                        (rid, agent, input, QUEUED if queued else RUNNING, None, None, now, now))
        if owner:
            self.db.execute("INSERT OR IGNORE INTO run_owners (run_id, owner) VALUES (?,?)",
                            (rid, owner))
        self.db.commit()
        return rid

    def owner(self, rid: str) -> str | None:
        row = self.db.execute("SELECT owner FROM run_owners WHERE run_id=?", (rid,)).fetchone()
        return row[0] if row else None

    # --- queue (worker pool) -----------------------------------------------------------
    CLAIM_TIMEOUT = 60.0  # a claimed-but-not-completed entry older than this is reclaimable

    def enqueue(self, rid: str) -> None:
        """Put a run on the worker queue (idempotent)."""
        self.db.execute(
            "INSERT OR IGNORE INTO run_queue (run_id, status, enqueued_at) VALUES (?, 'pending', ?)",
            (rid, self.clock()))
        self.db.commit()

    def claim_next(self, worker_id: str, timeout: float = CLAIM_TIMEOUT) -> str | None:
        """Atomically claim the oldest pending run for this worker.

        Runs inside BEGIN IMMEDIATE so two workers can never claim the same run;
        a busy database (another claim in flight) returns None to poll again.
        Claims older than `timeout` (worker crashed mid-run) are reclaimed first.
        """
        now = self.clock()
        try:
            self.db.execute("BEGIN IMMEDIATE")
            self.db.execute(
                "UPDATE run_queue SET status='pending', claimed_at=NULL, claimed_by=NULL "
                "WHERE status='claimed' AND claimed_at < ?", (now - timeout,))
            row = self.db.execute(
                "SELECT run_id FROM run_queue WHERE status='pending' "
                "ORDER BY enqueued_at LIMIT 1").fetchone()
            if row:
                self.db.execute(
                    "UPDATE run_queue SET status='claimed', claimed_at=?, claimed_by=? "
                    "WHERE run_id=?", (now, worker_id, row[0]))
            self.db.commit()
            return row[0] if row else None
        except sqlite3.OperationalError:
            self.db.rollback()
            return None

    def complete_queue(self, rid: str) -> None:
        """Remove a run from the queue (after a worker has taken it)."""
        self.db.execute("DELETE FROM run_queue WHERE run_id=?", (rid,))
        self.db.commit()

    def queue_list(self) -> list[tuple]:
        return self.db.execute(
            "SELECT run_id, status, enqueued_at, claimed_by FROM run_queue "
            "ORDER BY enqueued_at").fetchall()

    def queue_depth(self) -> int:
        return self.db.execute("SELECT COUNT(*) FROM run_queue").fetchone()[0]

    def get(self, rid: str) -> RunInfo:
        row = self.db.execute("SELECT * FROM runs2 WHERE id=?", (rid,)).fetchone()
        if not row:
            raise KeyError(f"no run {rid}")
        return RunInfo(*row)

    def exists(self, rid: str) -> bool:
        return self.db.execute("SELECT 1 FROM runs2 WHERE id=?", (rid,)).fetchone() is not None

    def list(self, n: int = 20) -> list[RunInfo]:
        return [RunInfo(*r) for r in self.db.execute(
            "SELECT * FROM runs2 ORDER BY created DESC LIMIT ?", (n,))]

    # --- lease -------------------------------------------------------------------------
    LEASE_TTL = 30.0  # seconds; long enough for normal execution, short enough to recover

    def _try_acquire_lease(self, rid: str, owner_id: str) -> bool:
        """Atomically acquire the lease for this run. Returns True if acquired.

        Fails fast (busy_timeout=0 for this attempt) when another connection holds the
        write lock, i.e. is already executing this run. Also cleans up any expired or
        stale lease for this run (stale = run not RUNNING).
        """
        now = self.clock()
        expires = now + self.LEASE_TTL
        self.db.execute("PRAGMA busy_timeout = 0")
        try:
            # Clean up expired or stale lease for this run.
            # Stale = lease exists but the run reached a terminal state (crashed
            # process didn't release). Non-terminal runs (RUNNING/WAITING/QUEUED)
            # keep their lease: a live holder sits between acquire and _set(RUNNING).
            self.db.execute(
                "DELETE FROM run_leases WHERE run_id=? AND (expires_at < ? OR "
                "run_id NOT IN (SELECT id FROM runs2 WHERE status IN (?,?,?)))",
                (rid, now, RUNNING, WAITING, QUEUED))
            # Try to acquire
            cur = self.db.execute(
                "INSERT OR IGNORE INTO run_leases (run_id, owner_id, acquired_at, expires_at) "
                "VALUES (?,?,?,?)",
                (rid, owner_id, now, expires))
            self.db.commit()
            return cur.rowcount == 1
        except sqlite3.OperationalError:
            # Database locked by another connection executing this run. Drop any
            # half-open write transaction so the next poll reads fresh state.
            self.db.rollback()
            return False
        finally:
            self.db.execute(f"PRAGMA busy_timeout = {int(self.busy_timeout)}")

    def _release_lease(self, rid: str, owner_id: str) -> None:
        """Release the lease if we own it."""
        self.db.execute(
            "DELETE FROM run_leases WHERE run_id=? AND owner_id=?", (rid, owner_id))
        self.db.commit()

    def _refresh_lease(self, rid: str, owner_id: str) -> bool:
        """Extend the lease TTL. Returns True if we still own it."""
        now = self.clock()
        expires = now + self.LEASE_TTL
        cur = self.db.execute(
            "UPDATE run_leases SET expires_at=? WHERE run_id=? AND owner_id=?",
            (expires, rid, owner_id))
        self.db.commit()
        return cur.rowcount == 1

    def _acquire_and_classify(self, rid: str, owner_id: str) -> tuple[bool, RunInfo | None]:
        """Try to take the lease; if we got it, return (True, result-or-None).

        A terminal run is released again and returned so the caller reports it
        instead of replaying the body. (False, None) means someone else holds it.
        """
        if not self._try_acquire_lease(rid, owner_id):
            return False, None
        info = self.get(rid)
        self.db.commit()
        if info.status in TERMINAL:
            self._release_lease(rid, owner_id)
            return True, info
        return True, None

    def _wait_for_lease(self, rid: str, owner_id: str,
                        timeout: float = LEASE_TTL + 1.0) -> RunInfo | None:
        """Wait for a run's lease, then take over or report the run as it stands.

        A waiter never takes a lease that is still valid: only an expired lease (a
        crashed holder) is cleaned up and taken over, so a slow but live body cannot
        be executed a second time. Polls are reads plus a commit; a write is
        attempted only once the lease is gone or expired, which keeps a parked waiter
        off the writer lock.

        Returns the run if it finished while we waited (the caller must not execute
        the body again), None once we own the lease. A run still held by a live
        holder after `timeout` is returned in its current state (usually RUNNING) for
        the caller to report; it is never re-executed.
        """
        deadline = self.clock() + timeout
        while self.clock() < deadline:
            info = self.get(rid)
            lease = self.db.execute(
                "SELECT expires_at FROM run_leases WHERE run_id=?", (rid,)).fetchone()
            # End the read transaction: the Postgres shim holds one open until
            # commit (a bare SELECT autocommits on SQLite); without this the next
            # poll could keep reading an old snapshot.
            self.db.commit()
            if info.status in TERMINAL:
                return info
            if lease is None or lease[0] < self.clock():
                acquired, finished = self._acquire_and_classify(rid, owner_id)
                if acquired:
                    return finished
            time.sleep(0.05)
        # Timeout: only an expired lease may be taken over; a live holder keeps it and
        # the caller gets the run's current state instead.
        acquired, finished = self._acquire_and_classify(rid, owner_id)
        if acquired:
            return finished
        info = self.get(rid)
        self.db.commit()
        return info

    def _set(self, rid: str, status: str, output: str | None = None, error: str | None = None):
        self.db.execute("UPDATE runs2 SET status=?, output=?, error=?, updated=? WHERE id=?",
                        (status, output, error, self.clock(), rid))
        self.db.commit()

    def steps(self, rid: str) -> list[tuple]:
        return self.db.execute(
            "SELECT seq, kind, name, status, substr(output,1,200) FROM steps "
            "WHERE run_id=? ORDER BY seq", (rid,)).fetchall()

    def execute(self, rid: str, body: Callable[["Context"], str]) -> RunInfo:
        """Run (or resume) `body` under the journal. Never raises for agent failures.

        A run that is already DONE is returned as-is: its body is not replayed.
        Otherwise a per-run lease prevents concurrent execution of the same run
        (e.g. dashboard background thread + CLI both resuming at once). If another
        holder has the lease, waits for it (up to one lease TTL, then reports the
        run's current state) and never runs the body a second time.
        """
        owner_id = uuid.uuid4().hex[:8]
        # A finished run is final: return its recorded result instead of replaying
        # the body (replaying used to double-run bodies that have no journal steps).
        row = self.db.execute("SELECT status FROM runs2 WHERE id=?", (rid,)).fetchone()
        self.db.commit()
        if row and row[0] == DONE:
            return self.get(rid)
        if not self._try_acquire_lease(rid, owner_id):
            # Another holder has the lease; wait for it, then either take over or
            # return what it finished with (never run the body twice).
            info = self._wait_for_lease(rid, owner_id)
            if info is not None:
                return info
        
        ctx = Context(self, rid, owner_id)
        self._set(rid, RUNNING)
        try:
            out = body(ctx)
            self._set(rid, DONE, output=out)
        except Suspend as s:
            self._set(rid, s.status, error=s.reason)
        except Exception as exc:  # noqa: BLE001 - a failed run is data, not a crash
            self._set(rid, FAILED, error=f"{type(exc).__name__}: {exc}")
        finally:
            self._release_lease(rid, owner_id)
        return self.get(rid)

    # --- approvals -------------------------------------------------------------------
    def pending_approvals(self) -> list[tuple]:
        return self.db.execute(
            "SELECT id, run_id, tool, args, datetime(created,'unixepoch','localtime') "
            "FROM approvals WHERE status='pending' ORDER BY id").fetchall()

    def decide(self, approval_id: int, approve: bool) -> str:
        """Record a decision; returns the run id to resume."""
        row = self.db.execute("SELECT run_id, status FROM approvals WHERE id=?",
                              (approval_id,)).fetchone()
        if not row:
            raise KeyError(f"no approval {approval_id}")
        if row[1] != "pending":
            raise ValueError(f"approval {approval_id} already {row[1]}")
        self.db.execute("UPDATE approvals SET status=?, decided=? WHERE id=?",
                        ("approved" if approve else "denied", self.clock(), approval_id))
        self.db.commit()
        return row[0]

    def confirm_unknown(self, rid: str, happened: bool) -> None:
        """Human resolution for a write that crashed mid-flight."""
        self.db.execute(
            "UPDATE steps SET status='done', output=?, finished=? "
            "WHERE run_id=? AND status='started'",
            (json.dumps("confirmed by user: it happened" if happened
                        else "confirmed by user: it did not happen; not retried"),
             self.clock(), rid))
        self.db.commit()


class Context:
    """Handed to agent code. Each call to `step` consumes the next sequence number."""

    def __init__(self, rt: Runtime, rid: str, owner: str | None = None):
        self.rt, self.rid, self.seq, self.owner = rt, rid, 0, owner

    def _touch(self) -> None:
        """Refresh our lease: a step is proof the holder is still alive."""
        if self.owner:
            self.rt._refresh_lease(self.rid, self.owner)

    def _row(self, seq: int):
        return self.rt.db.execute(
            "SELECT kind, name, input, status, output FROM steps WHERE run_id=? AND seq=?",
            (self.rid, seq)).fetchone()

    def step(self, kind: str, name: str, input: Any, fn: Callable[[], Any],
             side_effect: bool = False) -> Any:
        seq, self.seq = self.seq, self.seq + 1
        enc = json.dumps(input, sort_keys=True, default=str)
        row = self._row(seq)
        if row:
            r_kind, r_name, r_input, status, output = row
            if (r_kind, r_name) != (kind, name) or r_input != enc:
                raise Mismatch(f"step {seq}: journal has {r_kind}:{r_name}, code asked "
                               f"{kind}:{name} (inputs changed?)")
            if status == "done":
                return json.loads(output)
            if status == "started" and side_effect:
                raise Suspend(ATTENTION, f"step {seq} ({name}) may have run before a crash; "
                                         f"confirm with `foreman confirm {self.rid} yes|no`")
            # a read step that crashed mid-flight is safe to just run again
        else:
            self.rt.db.execute(
                "INSERT INTO steps (run_id,seq,kind,name,input,status,started) "
                "VALUES (?,?,?,?,?,'started',?)",
                (self.rid, seq, kind, name, enc, self.rt.clock()))
            self.rt.db.commit()
        self._touch()                       # a step may be a slow LLM call; hold the lease
        result = fn()
        self.rt.db.execute(
            "UPDATE steps SET status='done', output=?, finished=? WHERE run_id=? AND seq=?",
            (json.dumps(result, default=str), self.rt.clock(), self.rid, seq))
        self.rt.db.commit()
        self._touch()
        return result

    def approval(self, tool: str, args: dict) -> bool:
        """Durable approval: suspends the run until a human decides, then replays."""
        seq, self.seq = self.seq, self.seq + 1
        db = self.rt.db
        db.execute("INSERT OR IGNORE INTO approvals (run_id,seq,tool,args,status,created) "
                   "VALUES (?,?,?,?,'pending',?)",
                   (self.rid, seq, tool, json.dumps(args, sort_keys=True), self.rt.clock()))
        db.commit()
        status = db.execute("SELECT status FROM approvals WHERE run_id=? AND seq=?",
                            (self.rid, seq)).fetchone()[0]
        if status == "pending":
            raise Suspend(WAITING, f"waiting for approval of {tool}")
        return status == "approved"
