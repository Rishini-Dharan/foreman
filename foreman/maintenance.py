"""Delete old finished runs and stale cache entries (`foreman prune`)."""

from __future__ import annotations

import contextlib
import sqlite3
import time
from typing import Any

from .runtime import DONE, FAILED, Runtime

_RUN_TABLES = ("steps", "approvals", "run_leases")
# (table, timestamp column); these rows are copies or caches
_BY_AGE = (("runs", "ts"), ("cache", "ts"), ("embed_cache", "ts"))


def _exists(db: Any, table: str) -> bool:
    row = db.execute("SELECT 1 FROM sqlite_master WHERE name=?", (table,)).fetchone()
    return row is not None


def prune(db: Any, days: float, now: float | None = None, dry_run: bool = False) -> dict[str, int]:
    """Delete what is older than `days`; returns how many rows of each kind.

    Runs go only when they are done or failed, and a multi-agent plan only as a whole.
    Anything waiting for a person stays. So do the LLM cost log and answers in memory.
    """
    Runtime(db)  # creates the run tables on a new database
    cutoff = (time.time() if now is None else now) - days * 86400
    if not dry_run:
        # Read and delete in one transaction: a failed run may be resumed at any moment.
        db.commit()
        db.execute("BEGIN IMMEDIATE")
    groups: dict[str, list[tuple[str, str, float]]] = {}
    for rid, status, updated in db.execute("SELECT id, status, updated FROM runs2").fetchall():
        groups.setdefault(rid.split(".")[0], []).append((rid, status, updated))
    queued = {r[0] for r in db.execute("SELECT run_id FROM run_queue").fetchall()}
    old = [
        (rid,)
        for group in groups.values()
        if all(s in (DONE, FAILED) and u < cutoff and r not in queued for r, s, u in group)
        for rid, _, _ in group
    ]
    counts = {"runs": len(old)}
    if not dry_run:
        for table in _RUN_TABLES:
            db.executemany(f"DELETE FROM {table} WHERE run_id=?", old)
        # An answer in memory outlives its run and must stay with its owner; '' = nobody's.
        db.executemany("INSERT OR IGNORE INTO run_owners (run_id, owner) VALUES (?, '')", old)
        db.executemany("DELETE FROM runs2 WHERE id=?", old)
        db.execute(
            "DELETE FROM run_owners WHERE run_id NOT IN (SELECT id FROM runs2)"
            + (
                " AND 'run:' || run_id NOT IN (SELECT ref FROM mem_chunks WHERE source='run')"
                if _exists(db, "mem_chunks")
                else ""
            )
        )
    for table, column in _BY_AGE:
        name = "old_log" if table == "runs" else table
        if not _exists(db, table):
            continue
        counts[name] = db.execute(
            f"SELECT COUNT(*) FROM {table} WHERE {column} < ?", (cutoff,)
        ).fetchone()[0]
        if not dry_run:
            db.execute(f"DELETE FROM {table} WHERE {column} < ?", (cutoff,))
    db.commit()
    if not dry_run and isinstance(db, sqlite3.Connection):
        # Gives the space back to the disk; skipped when another process is using the file.
        with contextlib.suppress(sqlite3.OperationalError):
            db.execute("VACUUM")
    return counts
