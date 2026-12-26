"""Store: LLM call log (cost/latency), response cache, agent runs, alert dedupe.

SQLite by default; Postgres when the path is a postgres:// URL (see foreman.db).
"""

from __future__ import annotations

import contextlib
import json
import sqlite3
import time
from pathlib import Path
from typing import Any, cast

from .db import add_column, connect_db, has_index, is_pg_url

SCHEMA = """
CREATE TABLE IF NOT EXISTS llm_calls (
  id INTEGER PRIMARY KEY, ts REAL, provider TEXT, model TEXT, ok INTEGER,
  latency_ms REAL, prompt_tokens INTEGER, completion_tokens INTEGER,
  cost_usd REAL, cached INTEGER, error TEXT, run_id TEXT);
CREATE TABLE IF NOT EXISTS cache (key TEXT PRIMARY KEY, ts REAL, response TEXT);
CREATE TABLE IF NOT EXISTS runs (
  id INTEGER PRIMARY KEY, ts REAL, agent TEXT, input TEXT, output TEXT, trace TEXT, ok INTEGER);
CREATE TABLE IF NOT EXISTS alerts (key TEXT PRIMARY KEY, ts REAL, title TEXT);
"""


class Store:
    def __init__(self, path: Path | str = ":memory:") -> None:
        if path != ":memory:" and not is_pg_url(path):
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.db = connect_db(path, check_same_thread=False)
        self.db.executescript(SCHEMA)
        # Backfill run_id on pre-existing databases (created before the column existed).
        add_column(self.db, "llm_calls", "run_id", "TEXT")
        if not has_index(self.db, "llm_calls_ts"):
            with contextlib.suppress(sqlite3.OperationalError):  # only for speed
                self.db.executescript(
                    "CREATE INDEX IF NOT EXISTS llm_calls_ts ON llm_calls (ts, run_id, cost_usd);"
                )

    def close(self) -> None:
        self.db.close()

    def __enter__(self) -> Store:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def __del__(self) -> None:  # safety net; prefer close() / `with Store(...)`
        with contextlib.suppress(Exception):
            self.db.close()

    # --- llm log -----------------------------------------------------------------
    def log_call(self, run_id: str | None = None, **row: Any) -> None:
        cols = (
            "provider",
            "model",
            "ok",
            "latency_ms",
            "prompt_tokens",
            "completion_tokens",
            "cost_usd",
            "cached",
            "error",
        )
        self.db.execute(
            f"INSERT INTO llm_calls (ts,run_id,{','.join(cols)}) "
            f"VALUES (?{',?' * (1 + len(cols))})",
            (time.time(), run_id, *(row.get(c) for c in cols)),
        )
        self.db.commit()

    def stats(self) -> list[tuple]:
        return cast(
            list[tuple[Any, ...]],
            self.db.execute("""
          SELECT provider, COUNT(*), SUM(ok), SUM(cached),
                 ROUND(AVG(CASE WHEN cached=0 THEN latency_ms END)),
                 ROUND(COALESCE(SUM(cost_usd),0), 5)
          FROM llm_calls GROUP BY provider ORDER BY 2 DESC""").fetchall(),
        )

    # --- cache -------------------------------------------------------------------
    def cache_get(self, key: str, ttl_s: float) -> dict | None:
        row = self.db.execute("SELECT ts, response FROM cache WHERE key=?", (key,)).fetchone()
        if row and time.time() - row[0] < ttl_s:
            return cast(dict[Any, Any], json.loads(row[1]))
        return None

    def cache_put(self, key: str, response: dict) -> None:
        self.db.execute(
            "INSERT OR REPLACE INTO cache VALUES (?,?,?)", (key, time.time(), json.dumps(response))
        )
        self.db.commit()

    # --- runs --------------------------------------------------------------------
    def log_run(self, agent: str, input: str, output: str, trace: list, ok: bool) -> int:
        cur = self.db.execute(
            "INSERT INTO runs (ts,agent,input,output,trace,ok) VALUES (?,?,?,?,?,?)",
            (time.time(), agent, input, output, json.dumps(trace, default=str), int(ok)),
        )
        self.db.commit()
        return int(cur.lastrowid)

    def recent_runs(self, n: int = 10) -> list[tuple]:
        return cast(
            list[tuple[Any, ...]],
            self.db.execute(
                "SELECT id, datetime(ts,'unixepoch','localtime'), agent, ok, substr(input,1,60) "
                "FROM runs ORDER BY id DESC LIMIT ?",
                (n,),
            ).fetchall(),
        )

    # --- alert dedupe ------------------------------------------------------------
    def alert_is_new(self, key: str, title: str) -> bool:
        """Atomically record the alert; True only the first time this key is seen."""
        cur = self.db.execute(
            "INSERT OR IGNORE INTO alerts VALUES (?,?,?)", (key, time.time(), title)
        )
        self.db.commit()
        return bool(cur.rowcount == 1)

    def alert_forget(self, key: str) -> None:
        """Undo `alert_is_new` when the alert could not be produced, so it is retried."""
        self.db.execute("DELETE FROM alerts WHERE key=?", (key,))
        self.db.commit()
