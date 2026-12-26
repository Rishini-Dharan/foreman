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

import builtins
import contextlib
import hashlib
import json
import sqlite3
import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from . import policy as pol
from .db import add_column, connect_db, has_column, has_index
from .errors import AlreadyDecided, CannotResume, NotFound, outcome_unknown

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
  status TEXT, created REAL, decided REAL, digest TEXT, UNIQUE (run_id, seq));
CREATE TABLE IF NOT EXISTS run_leases (
  run_id TEXT PRIMARY KEY, owner_id TEXT, acquired_at REAL, expires_at REAL);
CREATE TABLE IF NOT EXISTS run_queue (
  run_id TEXT PRIMARY KEY, status TEXT, enqueued_at REAL,
  claimed_at REAL, claimed_by TEXT);
CREATE TABLE IF NOT EXISTS run_owners (
  run_id TEXT PRIMARY KEY, owner TEXT);
CREATE INDEX IF NOT EXISTS steps_started ON steps (started);
CREATE INDEX IF NOT EXISTS steps_finished ON steps (finished);
"""
# For databases of any version. The last one marks that all of them exist. They hold every
# column the frequent queries read: finding the rows by index and then fetching each one was
# slower than no index.
INDEXES = """
CREATE INDEX IF NOT EXISTS runs2_created ON runs2 (created, status);
CREATE INDEX IF NOT EXISTS runs2_updated ON runs2 (updated, status);
CREATE INDEX IF NOT EXISTS runs2_state ON runs2 (id, status, updated);
CREATE INDEX IF NOT EXISTS run_owners_owner ON run_owners (owner, run_id);
"""

# run statuses
RUNNING, WAITING, DONE, FAILED, ATTENTION, QUEUED = (
    "running",
    "waiting_approval",
    "done",
    "failed",
    "needs_attention",
    "queued",
)
# finished runs: a waiter returns their result instead of executing them again
TERMINAL = (DONE, FAILED, ATTENTION)


class Suspend(Exception):
    """Raised inside an agent to stop the run without failing it (e.g. awaiting approval)."""

    def __init__(self, status: str, reason: str) -> None:
        super().__init__(reason)
        self.status, self.reason = status, reason


class Mismatch(RuntimeError):
    """Replay diverged from the journal: agent code or inputs changed between attempts."""


class LeaseLost(RuntimeError):
    """Another executor took the run lease; this one must stop writing results."""


# what the agent reads as the result of a write that a person settled
CONFIRMED = {
    "yes": "confirmed by user: it happened",
    "no": "confirmed by user: it did not happen; not retried",
}
# the reason a run stops at such a write; the dashboard finds those runs by it
INTERRUPTED = "may have run before a crash"
# the reason on a run whose process died with nothing half-sent; resuming it is safe
STALLED = "the process running it stopped"
# one tool call for a client that is gone once the process died
_ONE_CALL = ("mcp_tool", "mcp_proxy_tool")
LEASE_LOST_MSG = (
    "lost the run lease to another executor mid-run; stopped without trusting this result"
)


def _interrupted(rid: str, seq: int, name: str, why: str = "") -> str:
    return (
        f"step {seq} ({name}) {INTERRUPTED}{why}; confirm with `foreman confirm {rid} yes|no|retry`"
    )


def _is_lock(exc: Exception) -> bool:
    """A lock or a lost race, which goes away by itself. Anything else needs a person."""
    text = str(exc).lower()
    return any(w in text for w in ("locked", "busy", "serializ", "deadlock"))


def approval_digest(tool: str, args: dict) -> str:
    """Canonical digest binding an approval to a specific tool call."""
    blob = json.dumps([tool, args], sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def _refresh_lease_on(
    db: Any, rid: str, owner_id: str, ttl: float, clock: Callable[[], float]
) -> bool:
    """Extend a lease on `db`. Returns True if the row is still ours."""
    cur = db.execute(
        "UPDATE run_leases SET expires_at=? WHERE run_id=? AND owner_id=?",
        (clock() + ttl, rid, owner_id),
    )
    db.commit()
    return cur.rowcount == 1


class LeaseHeartbeat:
    """Keep a run lease fresh from its own connection while the body executes.

    A single step (an LLM or tool call) can outlive the lease TTL. Without a
    heartbeat a waiting executor sees an expired lease, takes it over and runs the
    body a second time. The refresh happens every TTL/3, so two consecutive misses
    still land inside the TTL. It writes from a second connection because the
    body's connection can sit in a read transaction while a step blocks.

    Tradeoff: a process that hangs (rather than dies) keeps refreshing, so its run
    is never taken over. Killing a hung holder is an operator decision.
    """

    def __init__(
        self, db: Any, rid: str, owner_id: str, ttl: float, clock: Callable[[], float]
    ) -> None:
        self.db, self.rid, self.owner_id = db, rid, owner_id
        self.ttl, self.clock = ttl, clock
        self.interval = max(ttl / 3.0, 0.02)
        self.lost = False  # another executor took the lease (or the row vanished)
        self._stop = threading.Event()
        self._closed = False
        self._thread = threading.Thread(
            target=self._beat, name=f"lease-heartbeat-{rid}", daemon=True
        )

    def start(self) -> LeaseHeartbeat:
        self._thread.start()
        return self

    def stop(self) -> None:
        """Stop refreshing and close the heartbeat connection (idempotent)."""
        self._stop.set()
        if self._thread.is_alive():
            self._thread.join()
        if not self._closed:
            self._closed = True
            with contextlib.suppress(Exception):
                self.db.close()  # closing must never mask the result

    def _beat(self) -> None:
        while not self._stop.wait(self.interval):
            try:
                if not _refresh_lease_on(self.db, self.rid, self.owner_id, self.ttl, self.clock):
                    self.lost = True
                    return
            except sqlite3.OperationalError:
                # A transient lock; the lease has a full TTL of slack, so the next
                # beat still lands before a waiter could take it over.
                continue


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
    BUSY_TIMEOUT_MS = 5000  # a write waits for a transient lock instead of failing

    def __init__(
        self,
        db: sqlite3.Connection,
        clock: Callable[[], float] = time.time,
        busy_timeout: int = BUSY_TIMEOUT_MS,
    ) -> None:
        self.db, self.clock = db, clock
        # WAL mode keeps readers off the writer; the busy timeout absorbs the brief
        # lock a background resume holds, so an approve/complete does not fail at once.
        self.db.execute("PRAGMA journal_mode = WAL")
        self.db.execute(f"PRAGMA busy_timeout = {int(busy_timeout)}")
        self.busy_timeout = busy_timeout
        # The newest column marks an up-to-date schema, so most connections run no DDL.
        if not has_column(self.db, "steps", "writes"):
            with contextlib.suppress(sqlite3.OperationalError):
                self.db.executescript(SCHEMA)
                # Another connection is initializing the schema; tables already exist
            self._ensure_migrations()
        if not has_index(self.db, "run_owners_owner"):
            with contextlib.suppress(sqlite3.OperationalError):
                self.db.executescript(INDEXES)  # only for speed: a busy database can wait

    def _ensure_migrations(self) -> None:
        """Backward-compatible schema upgrades for existing DBs."""
        add_column(self.db, "approvals", "digest", "TEXT")
        add_column(self.db, "steps", "writes", "INTEGER")  # last: see __init__

    # --- runs ------------------------------------------------------------------------
    def create(
        self,
        agent: str,
        input: str,
        rid: str | None = None,
        queued: bool = False,
        owner: str | None = None,
    ) -> str:
        """New run. `rid` lets a parent give children deterministic ids (<parent>.<n>).
        `queued=True` creates it in QUEUED status (for `enqueue` + a worker to pick up).
        `owner` binds the run to an authenticated user (None = local, unowned)."""
        rid = rid or uuid.uuid4().hex[:10]
        now = self.clock()
        self.db.execute(
            "INSERT INTO runs2 VALUES (?,?,?,?,?,?,?,?)",
            (rid, agent, input, QUEUED if queued else RUNNING, None, None, now, now),
        )
        if owner:
            self.db.execute(
                "INSERT OR IGNORE INTO run_owners (run_id, owner) VALUES (?,?)", (rid, owner)
            )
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
            "INSERT OR IGNORE INTO run_queue (run_id, status, enqueued_at) "
            "VALUES (?, 'pending', ?)",
            (rid, self.clock()),
        )
        self.db.commit()

    def claim_next(self, worker_id: str, timeout: float = CLAIM_TIMEOUT) -> str | None:
        """Atomically claim the oldest pending run for this worker.

        Runs inside BEGIN IMMEDIATE so two workers can never claim the same run;
        a busy database (another claim in flight) returns None to poll again. Any other
        database error is raised: a lost connection must not look like an empty queue.
        Claims older than `timeout` are reclaimed first, unless the run's lease is
        still fresh: then its worker is alive and simply busy with a long run.
        """
        now = self.clock()
        try:
            self.db.execute("BEGIN IMMEDIATE")
            self.db.execute(
                "UPDATE run_queue SET status='pending', claimed_at=NULL, claimed_by=NULL "
                "WHERE status='claimed' AND claimed_at < ? AND run_id NOT IN "
                "(SELECT run_id FROM run_leases WHERE expires_at >= ?)",
                (now - timeout, now),
            )
            row = self.db.execute(
                "SELECT run_id FROM run_queue WHERE status='pending' ORDER BY enqueued_at LIMIT 1"
            ).fetchone()
            claimed = False
            if row:
                # Postgres lets two workers read the same pending row; the condition here
                # makes the second one update nothing instead of running it twice.
                cur = self.db.execute(
                    "UPDATE run_queue SET status='claimed', claimed_at=?, claimed_by=? "
                    "WHERE run_id=? AND status='pending'",
                    (now, worker_id, row[0]),
                )
                claimed = cur.rowcount == 1
            self.db.commit()
            return row[0] if claimed else None
        except sqlite3.OperationalError as exc:
            self.db.rollback()
            if not _is_lock(exc):
                raise
            return None

    def complete_queue(self, rid: str) -> None:
        """Remove a run from the queue (after a worker has taken it)."""
        self.db.execute("DELETE FROM run_queue WHERE run_id=?", (rid,))
        self.db.commit()

    def queue_list(self) -> list[tuple]:
        return self.db.execute(
            "SELECT run_id, status, enqueued_at, claimed_by FROM run_queue ORDER BY enqueued_at"
        ).fetchall()

    def queue_depth(self) -> int:
        return self.db.execute("SELECT COUNT(*) FROM run_queue").fetchone()[0]

    def get(self, rid: str) -> RunInfo:
        row = self.db.execute("SELECT * FROM runs2 WHERE id=?", (rid,)).fetchone()
        if not row:
            raise NotFound(f"no run {rid}")
        return RunInfo(*row)

    def exists(self, rid: str) -> bool:
        return self.db.execute("SELECT 1 FROM runs2 WHERE id=?", (rid,)).fetchone() is not None

    def list(self, n: int = 20) -> list[RunInfo]:
        return [
            RunInfo(*r)
            for r in self.db.execute("SELECT * FROM runs2 ORDER BY created DESC LIMIT ?", (n,))
        ]

    # --- runs whose process died -------------------------------------------------------
    STALL_GRACE = 60.0  # seconds without a lease; a laptop that wakes up renews it in time

    def mark_stalled(self) -> builtins.list[str]:
        """Find runs that say `running` although nothing runs them, and say what to do.

        A write that was cut off waits for `foreman confirm`. A single MCP call nobody
        approved has failed, because its client is gone. The rest can be resumed. Queued
        runs are left alone: the next worker takes them again."""
        now = self.clock()
        stalled = (
            "status=? AND updated < ? "
            "AND id NOT IN (SELECT run_id FROM run_leases WHERE expires_at >= ?) "
            "AND id NOT IN (SELECT run_id FROM run_queue)"
        )
        params = (RUNNING, now - self.STALL_GRACE, now - self.STALL_GRACE)
        rows = self.db.execute(f"SELECT id, agent FROM runs2 WHERE {stalled}", params).fetchall()
        marked = []
        for rid, agent in rows:
            write = self.db.execute(
                "SELECT seq, name FROM steps WHERE run_id=? AND status='started' "
                "AND kind='tool' AND COALESCE(writes,1)=1",
                (rid,),
            ).fetchone()
            asked = self.db.execute("SELECT 1 FROM approvals WHERE run_id=?", (rid,)).fetchone()
            if write:
                status, error = ATTENTION, _interrupted(rid, *write)
            elif agent in _ONE_CALL and not asked:
                status, error = FAILED, f"{STALLED} before the call finished; call it again"
            else:
                status = ATTENTION
                error = f"{STALLED} before the end; continue with `foreman resume {rid}`"
            cur = self.db.execute(
                f"UPDATE runs2 SET status=?, error=?, updated=? WHERE id=? AND {stalled}",
                (status, error, now, rid, *params),
            )
            if cur.rowcount == 1:
                marked.append(rid)
        self.db.commit()
        return marked

    # --- lease -------------------------------------------------------------------------
    LEASE_TTL = 30.0  # seconds; long enough for normal execution, short enough to recover

    def _try_acquire_lease(self, rid: str, owner_id: str) -> bool:
        """Atomically acquire the lease for this run. Returns True if acquired.

        Fails fast on SQLite (busy_timeout=0 for this attempt) when another
        connection holds the write lock, i.e. is already executing this run; a
        Postgres conflict surfaces the same way through the shim. Also cleans up
        any expired or stale lease for this run (stale = run not terminal).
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
                (rid, now, RUNNING, WAITING, QUEUED),
            )
            # Try to acquire
            cur = self.db.execute(
                "INSERT OR IGNORE INTO run_leases (run_id, owner_id, acquired_at, expires_at) "
                "VALUES (?,?,?,?)",
                (rid, owner_id, now, expires),
            )
            self.db.commit()
            return cur.rowcount == 1
        except sqlite3.OperationalError:
            # Database locked by another connection executing this run. Drop any
            # half-open write transaction so the next poll reads fresh state.
            self.db.rollback()
            return False
        finally:
            self.db.execute(f"PRAGMA busy_timeout = {int(self.busy_timeout)}")

    def _retry_lease(self, rid: str, owner_id: str, before: tuple | None) -> bool:
        """Try again while only a busy database is in the way: nobody holds a valid lease,
        and the run is as it was `before`. Otherwise a stopped run would look finished to the
        caller, and nothing would continue it."""
        deadline = time.monotonic() + self.busy_timeout / 1000
        while time.monotonic() < deadline:
            now = self.db.execute(
                "SELECT status, updated FROM runs2 WHERE id=? "
                "AND NOT EXISTS (SELECT 1 FROM run_leases WHERE run_id=? AND expires_at >= ?)",
                (rid, rid, self.clock()),
            ).fetchone()
            self.db.commit()
            if now is None or before is None or tuple(now) != tuple(before):
                return False
            if self._try_acquire_lease(rid, owner_id):
                return True
            time.sleep(0.05)
        return False

    def _release_lease(self, rid: str, owner_id: str) -> None:
        """Release the lease if we own it."""
        self.db.execute("DELETE FROM run_leases WHERE run_id=? AND owner_id=?", (rid, owner_id))
        self.db.commit()

    def _refresh_lease(self, rid: str, owner_id: str) -> bool:
        """Extend the lease TTL. Returns True if we still own it."""
        return _refresh_lease_on(self.db, rid, owner_id, self.LEASE_TTL, self.clock)

    def _lease_connection(self) -> Any:
        """A second connection to the same database for the lease heartbeat, or None.

        In-memory SQLite cannot be shared with another connection, so those runs
        have no heartbeat (and no other process can see their lease either).
        """
        clone = getattr(self.db, "clone", None)
        if clone is not None:
            return clone()
        if isinstance(self.db, sqlite3.Connection):
            for _, name, path in self.db.execute("PRAGMA database_list").fetchall():
                if name == "main" and path:
                    # The heartbeat thread uses this connection, not the caller.
                    return connect_db(path, check_same_thread=False)
        return None

    def _start_heartbeat(self, rid: str, owner_id: str) -> LeaseHeartbeat | None:
        try:
            db = self._lease_connection()
        except Exception:  # noqa: BLE001 - no heartbeat is better than no run
            db = None
        if db is None:
            return None
        return LeaseHeartbeat(db, rid, owner_id, self.LEASE_TTL, self.clock).start()

    def _mark_lease_lost(self, rid: str, reason: str) -> None:
        """Record a lost lease, unless another holder already finished the run."""
        # One conditional write: a holder that finishes between a read and a write
        # must not have its DONE overwritten with ATTENTION.
        self.db.execute(
            "UPDATE runs2 SET status=?, output=NULL, error=?, updated=? "
            "WHERE id=? AND status NOT IN (?,?,?)",
            (ATTENTION, reason, self.clock(), rid, DONE, FAILED, ATTENTION),
        )
        self.db.commit()

    def _acquire_and_classify(self, rid: str, owner_id: str) -> tuple[bool, RunInfo | None]:
        """Try to take the lease; if we got it, return (True, result-or-None).

        A terminal run is released again and returned so the caller reports it
        instead of replaying the body. (False, None) means someone else holds it.
        """
        if not self._try_acquire_lease(rid, owner_id):
            return False, None
        run_info = self.get(rid)
        self.db.commit()
        if run_info.status in TERMINAL:
            self._release_lease(rid, owner_id)
            return True, run_info
        return True, None

    def _wait_for_lease(
        self, rid: str, owner_id: str, timeout: float | None = None
    ) -> RunInfo | None:
        """Wait for a run's lease, then take over or report the run as it stands.

        A waiter never takes a lease that is still valid: only an expired lease (a
        crashed holder) is cleaned up and taken over, so a slow but live body cannot
        be executed a second time. Polls are reads plus a commit; a write is
        attempted only once the lease is gone or expired, which keeps a parked waiter
        off the writer lock.

        Returns the run if it finished while we waited (the caller must not execute
        the body again), None once we own the lease. A run still held by a live
        holder after `timeout` (default: one lease TTL) is returned in its current
        state (usually RUNNING) for the caller to report; it is never re-executed.
        """
        if timeout is None:
            timeout = self.LEASE_TTL + 1.0
        deadline = self.clock() + timeout
        while self.clock() < deadline:
            run_info = self.get(rid)
            lease = self.db.execute(
                "SELECT expires_at FROM run_leases WHERE run_id=?", (rid,)
            ).fetchone()
            # End the read transaction: the Postgres shim holds one open until
            # commit (a bare SELECT autocommits on SQLite); without this the next
            # poll could keep reading an old snapshot.
            self.db.commit()
            if run_info.status in TERMINAL:
                return run_info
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
        run_info = self.get(rid)
        self.db.commit()
        return run_info

    def _set(
        self, rid: str, status: str, output: str | None = None, error: str | None = None
    ) -> None:
        self.db.execute(
            "UPDATE runs2 SET status=?, output=?, error=?, updated=? WHERE id=?",
            (status, output, error, self.clock(), rid),
        )
        self.db.commit()

    def steps(self, rid: str) -> builtins.list[tuple]:
        return self.db.execute(
            "SELECT seq, kind, name, status, substr(output,1,200) FROM steps "
            "WHERE run_id=? ORDER BY seq",
            (rid,),
        ).fetchall()

    def execute(self, rid: str, body: Callable[[Context], str]) -> RunInfo:
        """Run (or resume) `body` under the journal. Never raises for agent failures.

        A run that is already DONE is returned as-is: its body is not replayed.
        Otherwise a per-run lease prevents concurrent execution of the same run
        (e.g. dashboard background thread + CLI both resuming at once). If another
        holder has the lease, waits for it (up to one lease TTL, then reports the
        run's current state) and never runs the body a second time.

        While the body runs a heartbeat refreshes the lease from a second
        connection, so a step that outlives the TTL is not mistaken for a crash.
        If the lease is lost anyway (another executor took it over), the body is
        stopped and the run is marked `needs_attention` instead of writing a
        result the new holder is likely to write too.
        """
        owner_id = uuid.uuid4().hex[:8]
        # A finished run is final: return its recorded result instead of replaying
        # the body (replaying used to double-run bodies that have no journal steps).
        row = self.db.execute("SELECT status, updated FROM runs2 WHERE id=?", (rid,)).fetchone()
        self.db.commit()
        if row and row[0] == DONE:
            return self.get(rid)
        if not self._try_acquire_lease(rid, owner_id) and not self._retry_lease(rid, owner_id, row):
            # Another holder has the lease; wait for it, then either take over or
            # return what it finished with (never run the body twice).
            run_info = self._wait_for_lease(rid, owner_id)
            if run_info is not None:
                return run_info

        ctx = Context(self, rid, owner_id)
        self._set(rid, RUNNING)
        heartbeat = self._start_heartbeat(rid, owner_id)
        try:
            try:
                out = body(ctx)
            finally:
                if heartbeat is not None:
                    heartbeat.stop()  # no refresh after this, so `lost` is final
            if heartbeat is not None and heartbeat.lost:
                self._mark_lease_lost(rid, LEASE_LOST_MSG)
            else:
                self._set(rid, DONE, output=out)
        except LeaseLost as exc:
            self._mark_lease_lost(rid, str(exc))
        except Suspend as s:
            if heartbeat is not None and heartbeat.lost:
                self._mark_lease_lost(rid, LEASE_LOST_MSG)
            else:
                self._set(rid, s.status, error=s.reason)
        except Exception as exc:  # noqa: BLE001 - a failed run is data, not a crash
            if heartbeat is not None and heartbeat.lost:
                self._mark_lease_lost(rid, LEASE_LOST_MSG)
            else:
                self._set(rid, FAILED, error=f"{type(exc).__name__}: {exc}")
        finally:
            if heartbeat is not None:
                heartbeat.stop()  # idempotent; covers LeaseLost/Suspend paths
            self._release_lease(rid, owner_id)
        return self.get(rid)

    # --- approvals -------------------------------------------------------------------
    def pending_approvals(
        self, owner: str | None = None, limit: int | None = None, offset: int = 0
    ) -> builtins.list[tuple]:
        """Pending approvals, optionally scoped to one run owner (a user's sub).

        Args:
            owner: Filter by run owner (user sub).
            limit: Maximum number of approvals to return (None = no limit).
            offset: Number of approvals to skip.
        """
        if owner is None:
            sql = (
                "SELECT id, run_id, tool, args, datetime(created,'unixepoch','localtime') "
                "FROM approvals WHERE status='pending' ORDER BY id"
            )
            params: tuple[object, ...] = ()
        else:
            sql = (
                "SELECT a.id, a.run_id, a.tool, a.args, "
                "datetime(a.created,'unixepoch','localtime') "
                "FROM approvals a JOIN run_owners o ON o.run_id=a.run_id "
                "WHERE a.status='pending' AND o.owner=? ORDER BY a.id"
            )
            params = (owner,)

        if limit is not None:
            sql += " LIMIT ?"
            params = params + (limit,)
        if offset:
            sql += " OFFSET ?"
            params = params + (offset,)

        return self.db.execute(sql, params).fetchall()

    def pending_for(self, rid: str) -> tuple[int, str] | None:
        """(approval id, tool) a run waits for, itself or through a child run of a plan."""
        found: tuple[int, str] | None = self.db.execute(
            "SELECT id, tool FROM approvals WHERE status='pending' AND (run_id=? OR run_id LIKE ?) "
            "ORDER BY id LIMIT 1",
            (rid, f"{rid}.%"),
        ).fetchone()
        return found

    def pending_count(self, owner: str | None = None) -> int:
        sql, params = "SELECT COUNT(*) FROM approvals WHERE status='pending'", ()  # type: tuple[str, tuple]
        if owner is not None:
            sql += " AND run_id IN (SELECT run_id FROM run_owners WHERE owner=?)"
            params = (owner,)
        count: int = self.db.execute(sql, params).fetchone()[0]
        return count

    def decide(self, approval_id: int, approve: bool) -> str:
        """Record a decision; returns the run id to resume."""
        row = self.db.execute(
            "SELECT run_id, status FROM approvals WHERE id=?", (approval_id,)
        ).fetchone()
        if not row:
            raise NotFound(f"no approval {approval_id}")
        if row[1] != "pending":
            raise AlreadyDecided(f"approval {approval_id} already {row[1]}")
        cur = self.db.execute(
            "UPDATE approvals SET status=?, decided=? WHERE id=? AND status='pending'",
            ("approved" if approve else "denied", self.clock(), approval_id),
        )
        self.db.commit()
        if cur.rowcount != 1:  # someone else decided between the read and the write
            now = self.db.execute(
                "SELECT status FROM approvals WHERE id=?", (approval_id,)
            ).fetchone()
            raise AlreadyDecided(f"approval {approval_id} already {now[0] if now else 'removed'}")
        return row[0]

    def confirm_unknown(self, rid: str, happened: bool) -> None:
        """Human resolution for a write that crashed mid-flight.

        Only tool steps: an interrupted LLM call or child run is safe to run again, and
        must not have this text recorded as its result."""
        self.db.execute(
            "UPDATE steps SET status='done', output=?, finished=? "
            "WHERE run_id=? AND status='started' AND kind='tool'",
            (
                json.dumps(CONFIRMED["yes" if happened else "no"]),
                self.clock(),
                rid,
            ),
        )
        self.db.commit()

    def retry_unknown(self, rid: str) -> None:
        """The interrupted write never happened: forget the attempt so resume sends it.

        The next attempt is marked `started` again, so a second crash stops the run again."""
        self.settle(rid, "retry")

    def settle(self, rid: str, answer: str) -> None:
        """Answer for a write that a crash cut off: it happened (`yes`), it did not and is
        skipped (`no`), or it did not and resume sends it (`retry`).

        Refused unless the run has stopped and nobody holds its lease. While an executor
        may still be inside the write, a retry would send it twice. The check and the
        change are one statement, so an executor cannot start in between.
        """
        self.get(rid)  # an unknown id gets its own error
        where = (
            "WHERE run_id=? AND status='started' AND kind='tool' AND COALESCE(writes,1)=1 "
            "AND EXISTS (SELECT 1 FROM runs2 WHERE id=? AND status=?) "
            "AND NOT EXISTS (SELECT 1 FROM run_leases WHERE run_id=? AND expires_at >= ?)"
        )
        params = (rid, rid, ATTENTION, rid, self.clock())
        if answer == "retry":
            cur = self.db.execute(f"DELETE FROM steps {where}", params)
        else:
            cur = self.db.execute(
                f"UPDATE steps SET status='done', output=?, finished=? {where}",
                (json.dumps(CONFIRMED[answer]), self.clock(), *params),
            )
        self.db.commit()
        if cur.rowcount < 1:
            raise CannotResume(
                f"run {rid} has no interrupted write to settle, or is still running "
                f"(see `foreman show {rid}`)"
            )


class Context:
    """Handed to agent code. Each call to `step` consumes the next sequence number."""

    def __init__(self, rt: Runtime, rid: str, owner: str | None = None) -> None:
        self.rt, self.rid, self.seq, self.owner = rt, rid, 0, owner

    def _touch(self) -> None:
        """Refresh our lease: a step is proof the holder is still alive.

        Raises `LeaseLost` when the lease is no longer ours, so the body stops
        before writing results a new holder would write too. A transient lock is
        ignored: the lease still has most of its TTL, and the heartbeat retries.
        """
        if not self.owner:
            return
        try:
            held = self.rt._refresh_lease(self.rid, self.owner)
        except sqlite3.OperationalError:
            return
        if not held:
            raise LeaseLost(
                f"run {self.rid}: the lease was taken over by another "
                f"executor; stopping instead of duplicating work"
            )

    def _row(self, seq: int) -> Any:
        return self.rt.db.execute(
            "SELECT kind, name, input, status, output FROM steps WHERE run_id=? AND seq=?",
            (self.rid, seq),
        ).fetchone()

    def step(
        self, kind: str, name: str, input: Any, fn: Callable[[], Any], side_effect: bool = False
    ) -> Any:
        seq, self.seq = self.seq, self.seq + 1
        enc = json.dumps(input, sort_keys=True, default=str)
        row = self._row(seq)
        if row:
            r_kind, r_name, r_input, status, output = row
            if (r_kind, r_name) != (kind, name) or r_input != enc:
                raise Mismatch(
                    f"step {seq}: journal has {r_kind}:{r_name}, code asked "
                    f"{kind}:{name} (inputs changed?)"
                )
            if status == "done":
                return json.loads(output)
            if status == "started" and side_effect:
                raise Suspend(ATTENTION, _interrupted(self.rid, seq, name))
            # a read step that crashed mid-flight is safe to just run again
        else:
            self._refuse_gap(seq, kind, name)
            self.rt.db.execute(
                "INSERT INTO steps (run_id,seq,kind,name,input,status,started,writes) "
                "VALUES (?,?,?,?,?,'started',?,?)",
                (self.rid, seq, kind, name, enc, self.rt.clock(), int(side_effect)),
            )
            self.rt.db.commit()
        self._touch()  # a step may be a slow LLM call; hold the lease
        try:
            returned = fn()
        except Exception as exc:
            if side_effect and outcome_unknown(exc):
                # Like a crash: it may have arrived. The step stays `started`, so neither a
                # resume nor the model can send it again before a person has looked.
                why = f" or a lost reply ({type(exc).__name__})"
                raise Suspend(ATTENTION, _interrupted(self.rid, seq, name, why)) from exc
            raise
        self.rt.db.execute(
            "UPDATE steps SET status='done', output=?, finished=? WHERE run_id=? AND seq=?",
            (json.dumps(returned, default=str), self.rt.clock(), self.rid, seq),
        )
        self.rt.db.commit()
        self._touch()
        return returned

    def _refuse_gap(self, seq: int, kind: str, name: str) -> None:
        """Steps run in order, so an unused number the journal has already passed means the
        replay diverged. Running the step there could repeat a finished write."""
        asked = kind != "approval" and self._approval_row(seq)
        later = self.rt.db.execute(
            "SELECT 1 FROM steps WHERE run_id=? AND seq>? LIMIT 1", (self.rid, seq)
        ).fetchone()
        if asked or later:
            raise Mismatch(
                f"step {seq}: the journal is already past this point, code asked {kind}:{name}"
            )

    def _approval_row(self, seq: int) -> Any:
        return self.rt.db.execute(
            "SELECT tool, status FROM approvals WHERE run_id=? AND seq=?", (self.rid, seq)
        ).fetchone()

    def recorded(self, tool: str) -> bool | None:
        """Is the next journal entry a call of `tool`? None = nothing is recorded there."""
        row, asked = self._row(self.seq), self._approval_row(self.seq)
        if row is None and asked is None:
            return None
        return bool(
            (row and row[0] in ("tool", "approval") and row[1] == tool)
            or (asked and asked[0] == tool)
        )

    def finished(self) -> bool:
        """The next step has a saved result, so `step` will return it without executing."""
        row = self._row(self.seq)
        return row is not None and row[3] == "done"

    def authorize(
        self,
        tool: str,
        args: dict,
        decision: str,
        writes: bool,
        ask: Callable[[], bool] | None = None,
    ) -> str:
        """Gate a tool call: ALLOW (go on to `step`), DENY (policy) or ASK (the user said no).

        `decision` is what the policy says now, and it may have changed since the run
        started. On replay the journal decides whether approval was asked for: an approval
        takes a step number, so following the new policy would shift every later step and
        run finished writes again. A policy that now denies still stops a call that has
        not run yet. `ask` prompts in the terminal; without it an approval suspends the run.
        """
        row, asked = self._row(self.seq), self._approval_row(self.seq)
        if self.recorded(tool) is False:
            found = f"{row[0]}:{row[1]}" if row else f"approval:{asked[0]}"
            raise Mismatch(f"step {self.seq}: journal has {found}, code asked for {tool}")
        pending = asked is not None and asked[1] == "pending"
        answered = row is not None and row[0] == "approval" and row[3] == "done"
        if pending and not answered and decision == pol.DENY:
            # Nobody needs to answer this any more; do not leave it in the inbox.
            self.rt.db.execute(
                "UPDATE approvals SET status='denied', decided=? "
                "WHERE run_id=? AND seq=? AND status='pending'",
                (self.rt.clock(), self.rid, self.seq),
            )
            self.rt.db.commit()
            self.seq += 1
            return pol.DENY
        if asked or (row and row[0] == "approval") or (row is None and decision == pol.ASK):
            if answered or (ask is not None and (asked is None or pending)):
                ok = self.step("approval", tool, args, lambda: bool(ask and ask()))
            else:
                ok = self.approval(tool, args)
            if not ok:
                return pol.ASK
        row = self._row(self.seq)
        if row and row[0] == "tool" and (row[3] == "done" or writes):
            return pol.ALLOW  # `step` returns the saved result, or reports the crashed write
        return pol.DENY if decision == pol.DENY else pol.ALLOW

    def approval(self, tool: str, args: dict) -> bool:
        """Durable approval: suspends the run until a human decides, then replays."""
        seq, self.seq = self.seq, self.seq + 1
        db = self.rt.db
        digest = approval_digest(tool, args)
        db.execute(
            "INSERT OR IGNORE INTO approvals (run_id,seq,tool,args,status,created,digest) "
            "VALUES (?,?,?,?,'pending',?,?)",
            (self.rid, seq, tool, json.dumps(args, sort_keys=True), self.rt.clock(), digest),
        )
        # Backfill digest for legacy rows (created before digest binding existed).
        db.execute(
            "UPDATE approvals SET digest=? WHERE run_id=? AND seq=? AND digest IS NULL",
            (digest, self.rid, seq),
        )
        db.commit()
        row = db.execute(
            "SELECT status, digest FROM approvals WHERE run_id=? AND seq=?", (self.rid, seq)
        ).fetchone()
        status, stored_digest = row[0], row[1]
        if stored_digest and stored_digest != digest:
            return False
        if status == "pending":
            raise Suspend(WAITING, f"waiting for approval of {tool}")
        return status == "approved"
