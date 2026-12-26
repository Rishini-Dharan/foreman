"""Database connections: SQLite by default, Postgres when the target is a URL.

`connect_db()` returns a sqlite3 connection for file/`:memory:` targets and a
small shim over psycopg for `postgres://`/`postgresql://` targets. The shim
speaks just enough of the sqlite3 DB-API surface the codebase uses —
`execute`/`executemany`/`executescript` with `?` placeholders, tuple rows,
`rowcount`, `lastrowid`, `commit`/`rollback`/`close` — and translates the few
SQLite idioms that appear in our SQL:

  PRAGMA ...                     -> no-op (WAL/busy-timeout are SQLite concerns)
  BEGIN IMMEDIATE                -> BEGIN
  INSERT OR IGNORE INTO t ...    -> ... ON CONFLICT DO NOTHING
  INSERT OR REPLACE INTO t ...   -> ON CONFLICT <pk> DO UPDATE (known tables)
  id INTEGER PRIMARY KEY         -> id SERIAL PRIMARY KEY        (DDL)
  REAL                           -> DOUBLE PRECISION             (DDL)
  BLOB                           -> BYTEA                        (DDL)
  sqlite_master                  -> pg_tables in the search path
  datetime(x,'unixepoch'[,...])  -> to_timestamp(x)
  ? placeholders                 -> %s

psycopg errors are translated back to sqlite3 exceptions so existing
`except sqlite3.OperationalError` handlers (lease/claim races) keep working.

SQLite FTS5 statements are skipped here; `memory.py` has its own keyword search for
Postgres. Postgres support requires `foreman-ai[postgres]`.
"""

from __future__ import annotations

import contextlib
import re
import sqlite3
from collections.abc import Callable, Iterator
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from .errors import DatabaseUnavailable

_PG_PREFIXES = ("postgres://", "postgresql://")
_SERIAL_TABLES = {"llm_calls", "runs", "approvals", "mem_chunks"}
_REPLACE_ACTIONS = {
    "cache": "ON CONFLICT (key) DO UPDATE SET ts = EXCLUDED.ts, response = EXCLUDED.response",
    "mem_meta": "ON CONFLICT (k) DO UPDATE SET v = EXCLUDED.v",
    "embed_cache": "ON CONFLICT (key) DO UPDATE SET dim = EXCLUDED.dim, vec = EXCLUDED.vec, "
    "ts = EXCLUDED.ts",
}


def is_pg_url(target: Any) -> bool:
    return isinstance(target, str) and target.startswith(_PG_PREFIXES)


def display_target(target: Any) -> str:
    """A log-safe rendering of a DB target (passwords redacted)."""
    if not is_pg_url(target):
        return str(target)
    parts = urlsplit(str(target))
    user = parts.username or ""
    auth = f"{user}:***@" if parts.password else (f"{user}@" if user else "")
    return urlunsplit(
        (parts.scheme, f"{auth}{parts.hostname or ''}:{parts.port or 5432}", parts.path, "", "")
    )


def connect_db(target: Any, check_same_thread: bool = False, timeout: float | None = None) -> Any:
    """sqlite3 connection for paths/`:memory:`, PgConnection for PG URLs."""
    if is_pg_url(target):
        return PgConnection(target)
    return sqlite3.connect(
        str(target),
        check_same_thread=check_same_thread,
        timeout=timeout if timeout is not None else 5.0,
    )


def has_column(db: Any, table: str, column: str) -> bool:
    """Schema check that takes no write lock. `ALTER TABLE` waits for every open
    transaction on Postgres even when it has nothing to do."""
    if isinstance(db, PgConnection):
        row = db.execute(
            "SELECT 1 FROM pg_attribute WHERE attrelid = to_regclass(?) AND attname = ? "
            "AND NOT attisdropped",
            (table, column),
        ).fetchone()
        db.commit()
        return row is not None
    return any(r[1] == column for r in db.execute(f"PRAGMA table_info({table})").fetchall())


def has_index(db: Any, name: str) -> bool:
    """Like `has_column`: a check that takes no write lock."""
    if isinstance(db, PgConnection):
        found = db.execute("SELECT to_regclass(?)", (name,)).fetchone()[0]
        db.commit()
        return found is not None
    sql = "SELECT 1 FROM sqlite_master WHERE type='index' AND name=?"
    return db.execute(sql, (name,)).fetchone() is not None


def add_column(db: Any, table: str, column: str, kind: str) -> None:
    """Add a column to a table that an older version created."""
    if has_column(db, table, column):
        return
    try:
        db.execute(f"ALTER TABLE {table} ADD COLUMN {column} {kind}")
        db.commit()
    except sqlite3.OperationalError:
        db.rollback()
        if not has_column(db, table, column):  # else another connection was faster
            raise


def _strip_semi(sql: str) -> str:
    return sql.strip().rstrip(";").strip()


def _fix_round(sql: str) -> str:
    """Postgres round() needs numeric args; SQLite accepts floats. Cast inside ROUND(...)."""
    out, i = [], 0
    while True:
        j = sql.upper().find("ROUND(", i)
        if j < 0:
            out.append(sql[i:])
            break
        out.append(sql[i : j + 6])  # through "ROUND("
        depth, k = 1, j + 6
        while k < len(sql) and depth:
            if sql[k] == "(":
                depth += 1
            elif sql[k] == ")":
                depth -= 1
            k += 1
        inner = sql[j + 6 : k - 1]  # args inside the parens
        idx = _top_comma(inner)
        if idx < 0:
            out.append(f"CAST({inner} AS numeric))")
        else:
            out.append(f"CAST({inner[:idx]} AS numeric){inner[idx:]})")
        i = k
    return "".join(out)


def _top_comma(s: str) -> int:
    depth = 0
    for i, ch in enumerate(s):
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        elif ch == "," and depth == 0:
            return i
    return -1


def _translate(sql: str) -> str | None:
    """Translate one sqlite statement to Postgres; None means 'no-op' (PRAGMA)."""
    s = sql.strip()
    up = s.upper()
    if up.startswith("PRAGMA"):
        return None
    if up == "BEGIN" or up.startswith("BEGIN IMMEDIATE"):
        return "BEGIN"
    m = re.match(r"INSERT OR IGNORE INTO", s, re.I)
    if m:
        s = "INSERT INTO" + s[m.end() :]
        s = _strip_semi(s) + " ON CONFLICT DO NOTHING"
    else:
        m = re.match(r"INSERT OR REPLACE INTO\s+(\w+)", s, re.I)
        if m:
            s = re.sub(r"^INSERT OR REPLACE INTO", "INSERT INTO", s, flags=re.I)
            s = (
                _strip_semi(s)
                + " "
                + _REPLACE_ACTIONS.get(m.group(1).lower(), "ON CONFLICT DO NOTHING")
            )
    s = re.sub(r"datetime\(([\w.]+),'unixepoch'(?:,'localtime')?\)", r"to_timestamp(\1)", s)
    s = re.sub(
        r"date\(([\w.]+),'unixepoch'(?:,'localtime')?\)",
        r"to_char(to_timestamp(\1), 'YYYY-MM-DD')",
        s,
    )
    s = _fix_round(s)
    s = re.sub(
        r"COALESCE\(MAX\(([\w.]+)\.rowid\),\s*0\)",
        r"COALESCE(MAX(\1.ctid::text), '')",
        s,
        flags=re.I,
    )
    s = re.sub(r"COALESCE\(MAX\(rowid\),\s*0\)", "COALESCE(MAX(ctid::text), '')", s, flags=re.I)
    s = re.sub(r"\browid\b", "ctid", s, flags=re.I)
    s = re.sub(
        r"\bsqlite_master\b",
        "(SELECT tablename AS name FROM pg_tables "
        "WHERE schemaname = ANY(current_schemas(false))) AS sqlite_master",
        s,
    )
    return s.replace("?", "%s")


class _ProxyCursor:
    """Wraps a psycopg cursor, adding sqlite-style `lastrowid`."""

    def __init__(self, cur: Any, lastrowid: int | None = None) -> None:
        self._cur = cur
        self.lastrowid = lastrowid

    @property
    def rowcount(self) -> int:
        return self._cur.rowcount

    def fetchone(self) -> Any:
        return self._cur.fetchone()

    def fetchall(self) -> list:
        return self._cur.fetchall()

    def __iter__(self) -> Iterator[Any]:
        return iter(self._cur)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._cur, name)


class _DummyCursor:
    rowcount = 0
    lastrowid = None

    def fetchone(self) -> Any:
        return None

    def fetchall(self) -> list:
        return []

    def __iter__(self) -> Iterator[Any]:
        return iter(())


class PgConnection:
    """Minimal sqlite3-compatible facade over a psycopg connection."""

    def __init__(self, url: str) -> None:
        try:
            import psycopg
        except ImportError as e:
            raise ImportError(
                "Postgres support needs psycopg (the foreman[postgres] extra): "
                "pip install 'foreman-ai[postgres]'"
            ) from e
        self._url = url
        try:
            self._conn = psycopg.connect(url)
        except psycopg.OperationalError as e:
            why = " ".join(str(e).split())
            raise DatabaseUnavailable(f"cannot connect to {display_target(url)}: {why}") from e

    def clone(self) -> PgConnection:
        """A second connection to the same database (e.g. for the lease heartbeat)."""
        return PgConnection(self._url)

    # --- error translation -----------------------------------------------------
    def _guard(self, fn: Callable[..., Any]) -> Any:
        import psycopg

        try:
            return fn()
        except psycopg.errors.UniqueViolation as e:
            self.rollback()
            raise sqlite3.IntegrityError(str(e)) from e
        except psycopg.Error as e:
            self.rollback()
            raise sqlite3.OperationalError(str(e)) from e

    # --- DB-API ------------------------------------------------------------------
    def execute(self, sql: str, params: Any = ()) -> Any:
        translated = _translate(sql)
        if translated is None:
            return _DummyCursor()
        returning = False
        m = re.match(r"INSERT INTO\s+(\w+)", translated, re.I)
        if m and m.group(1).lower() in _SERIAL_TABLES:
            translated += " RETURNING id"
            returning = True

        def _do() -> _ProxyCursor:
            cur = self._conn.cursor()
            cur.execute(translated, params or ())
            lastrowid = None
            if returning:
                row = cur.fetchone()
                lastrowid = row[0] if row else None
            return _ProxyCursor(cur, lastrowid)

        return self._guard(_do)

    def executemany(self, sql: str, seq: Any) -> Any:
        translated = _translate(sql)
        if translated is None:
            return _DummyCursor()

        def _do() -> _ProxyCursor:
            cur = self._conn.cursor()
            cur.executemany(translated, list(seq))
            return _ProxyCursor(cur)

        return self._guard(_do)

    def executescript(self, script: str) -> Any:
        """Run a schema script; every one in this codebase is safe to run again.

        On Postgres IF NOT EXISTS does not cover two connections creating the same table
        at once: the second one fails after the first commits. By then the table is there,
        so running the script again succeeds."""
        for _ in range(4):
            try:
                return self._run_script(script)
            except sqlite3.IntegrityError:
                continue
            except sqlite3.OperationalError as e:
                if "already exists" not in str(e) and "concurrently" not in str(e):
                    raise
        return self._run_script(script)

    def _run_script(self, script: str) -> Any:
        # FTS5/trigger statements have no Postgres equivalent; skip them (and any
        # statement touching the FTS table) — see module docstring.
        out = _DummyCursor()
        for stmt in script.split(";\n"):
            st = stmt.strip()
            if not st:
                continue
            up = st.upper()
            if (
                "VIRTUAL TABLE" in up
                or up.startswith(("CREATE TRIGGER", "DROP TRIGGER"))
                or "MEM_FTS" in up
                or up == "END"
                or up.startswith("END ")
                or up.startswith("END\n")
            ):
                continue
            st = re.sub(r"\bid INTEGER PRIMARY KEY\b", "id SERIAL PRIMARY KEY", st, flags=re.I)
            st = re.sub(r"\bREAL\b", "DOUBLE PRECISION", st)
            st = re.sub(r"\bBLOB\b", "BYTEA", st)
            out = self.execute(st)
        self.commit()
        return out

    def commit(self) -> None:
        self._conn.commit()

    def rollback(self) -> None:
        with contextlib.suppress(Exception):
            self._conn.rollback()  # already rolled back / closed

    def close(self) -> None:
        self._conn.close()

    def __enter__(self) -> PgConnection:
        return self

    def __exit__(self, *exc: object) -> None:
        self.commit()
        self.close()
