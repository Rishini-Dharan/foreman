"""Worker pool: executes queued runs (`foreman ask --queue`, `foreman do --queue`).

Claims are atomic (see Runtime.claim_next), execution goes through the same
service.resume_run path as the CLI/dashboard (run lease included), and a claim
left behind by a crashed worker is reclaimed after CLAIM_TIMEOUT. Queued runs
execute with approve=None, i.e. write tools suspend the run WAITING for approval
exactly like `--detach`.
"""

from __future__ import annotations

import contextlib
import sqlite3
import sys
import threading
import time
import uuid
from collections.abc import Callable
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from pathlib import Path

from .db import connect_db
from .runtime import Runtime

RunOne = Callable[[str], str]


def _connect(db_path: str | Path) -> Runtime:
    return Runtime(connect_db(db_path, check_same_thread=False))


def _reconnect(db_path: str | Path, rt: Runtime) -> Runtime:
    """A new connection, or the broken one when the database is still away: using that
    fails again and brings us back here."""
    try:
        fresh = _connect(db_path)
    except sqlite3.OperationalError:
        return rt
    with contextlib.suppress(Exception):
        rt.db.close()
    return fresh


def _not_started(rid: str, exc: Exception) -> bool:
    print(
        f"[foreman-worker] {rid}: database error ({exc}); the claim timeout will reclaim it",
        file=sys.stderr,
    )
    return False


def drain(
    db_path: Path | str,
    run_one: RunOne,
    worker_id: str | None = None,
    reclaim_after: float = Runtime.CLAIM_TIMEOUT,
) -> int:
    """Claim and execute queued runs one at a time until the queue is empty.

    A run whose execution raises is still dequeued (poison runs must not wedge
    the queue); `run_one` is responsible for recording that failure on the run. Only a
    database error leaves it claimed: it says nothing about the run, and could not be
    recorded either. The claim timeout gives the run to a worker again.
    Returns how many runs were taken.
    """
    worker_id = worker_id or f"worker-{uuid.uuid4().hex[:8]}"
    rt = _connect(db_path)
    done = 0
    try:
        while (rid := rt.claim_next(worker_id, reclaim_after)) is not None:
            taken = True
            try:
                run_one(rid)
            except sqlite3.OperationalError as exc:
                taken = _not_started(rid, exc)
            except Exception as exc:  # noqa: BLE001 - report, keep draining
                print(f"[foreman-worker] {rid} failed: {exc}", file=sys.stderr)
            if taken:
                # A transient lock on dequeue must not abort the whole drain: the run
                # stays claimed and the reclaim timeout picks it up later.
                try:
                    rt.complete_queue(rid)
                except sqlite3.OperationalError as exc:
                    print(
                        f"[foreman-worker] {rid}: could not dequeue ({exc}); "
                        f"the claim timeout will reclaim it",
                        file=sys.stderr,
                    )
            done += 1
    finally:
        rt.db.close()
    return done


def serve(
    db_path: Path | str,
    run_one: RunOne,
    concurrency: int = 1,
    poll: float = 0.5,
    once: bool = False,
    worker_id: str | None = None,
    stop: threading.Event | None = None,
    reclaim_after: float = Runtime.CLAIM_TIMEOUT,
) -> int:
    """Execute queued runs with a thread pool. Forever polling, unless `once`.

    Claims happen on this thread only; each job runs on a pool thread with its
    own connections (see the CLI's run_one). Returns how many runs were taken.
    """
    worker_id = worker_id or f"worker-{uuid.uuid4().hex[:8]}"
    stop = stop if stop is not None else threading.Event()
    rt = _connect(db_path)
    taken, down = 0, 0
    futures: set = set()
    try:
        with ThreadPoolExecutor(max_workers=max(1, concurrency)) as ex:
            while not stop.is_set():
                while len(futures) < max(1, concurrency) and not stop.is_set():
                    try:
                        rid = rt.claim_next(worker_id, reclaim_after)
                    except sqlite3.OperationalError as exc:
                        if once:
                            raise
                        down += 1
                        print(f"[foreman-worker] database error: {exc}", file=sys.stderr)
                        stop.wait(min(30.0, poll * 2 ** min(down, 8)))
                        rt = _reconnect(db_path, rt)
                        break
                    down = 0
                    if rid is None:
                        break
                    taken += 1
                    try:
                        futures.add(ex.submit(_run_guarded, db_path, rid, run_one))
                    except RuntimeError:  # pool shutting down
                        rt.complete_queue(rid)
                        raise
                if futures:
                    finished, futures = wait(futures, timeout=poll, return_when=FIRST_COMPLETED)
                    for f in finished:
                        f.result()  # _run_guarded never raises
                    continue
                if once:
                    break
                stop.wait(poll)
    finally:
        rt.db.close()
    return taken


def _run_guarded(db_path: Path | str, rid: str, run_one: RunOne) -> None:
    taken = True
    try:
        run_one(rid)
    except sqlite3.OperationalError as exc:
        taken = _not_started(rid, exc)
    except Exception as exc:  # noqa: BLE001 - report, keep serving
        print(f"[foreman-worker] {rid} failed: {exc}", file=sys.stderr)
    if taken:
        # A concurrent completion can collide on the writer lock; the runtime's busy
        # timeout covers brief waits, and the retry covers the rest. If it still fails
        # the claim timeout reclaims the entry. If we cannot even open a connection,
        # the claim timeout reclaims the entry instead of crashing the worker.
        rt = None
        try:
            rt = _connect(db_path)  # own connection per pool thread
        except sqlite3.OperationalError as exc:
            print(
                f"[foreman-worker] {rid}: could not open db ({exc}); "
                f"the claim timeout will reclaim it",
                file=sys.stderr,
            )
        if rt is not None:
            try:
                for attempt in range(10):
                    try:
                        rt.complete_queue(rid)
                        break
                    except sqlite3.OperationalError:
                        if attempt == 9:
                            print(
                                f"[foreman-worker] {rid}: could not dequeue (locked); "
                                "claim timeout will reclaim it",
                                file=sys.stderr,
                            )
                        time.sleep(0.05)
            finally:
                rt.db.close()
