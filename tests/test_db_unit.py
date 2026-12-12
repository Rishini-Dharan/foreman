"""Hermetic unit tests for the pure helpers and the PgConnection facade in foreman/db.py.

No Postgres server and no network: psycopg is replaced by a fake module in
``sys.modules`` (db.py imports it lazily inside functions).
"""

import sqlite3
import sys
import types

import pytest

from foreman.db import (
    PgConnection,
    _DummyCursor,
    _fix_round,
    _ProxyCursor,
    _strip_semi,
    _top_comma,
    _translate,
    connect_db,
    display_target,
    is_pg_url,
)


class FakeCursor:
    """Stands in for a psycopg cursor, recording what it was asked to run."""

    rowcount = 0
    description = ("n",)

    def __init__(self, conn):
        self._conn = conn
        self.executed = []

    def execute(self, sql, params=None):
        if self._conn is not None and self._conn.fail is not None:
            raise self._conn.fail
        self.executed.append((sql, params))

    def executemany(self, sql, seq):
        self.executed.append((sql, list(seq)))

    def fetchone(self):
        return (7,)

    def fetchall(self):
        return [(7,)]

    def __iter__(self):
        return iter([(7,), (8,)])


class FakeConn:
    """Stands in for a psycopg connection."""

    def __init__(self, url=""):
        self.url = url
        self.cursors = []
        self.commits = 0
        self.rollbacks = 0
        self.closes = 0
        self.fail = None

    def cursor(self):
        cur = FakeCursor(self)
        self.cursors.append(cur)
        return cur

    def commit(self):
        self.commits += 1

    def rollback(self):
        self.rollbacks += 1

    def close(self):
        self.closes += 1


def _install_fake_psycopg(monkeypatch):
    """Inject a fake ``psycopg`` module; return (opened connections, module)."""
    mod = types.ModuleType("psycopg")
    conns = []

    class FakeError(Exception):
        pass

    class FakeUniqueViolation(FakeError):
        pass

    def connect(url):
        conn = FakeConn(url)
        conns.append(conn)
        return conn

    mod.connect = connect
    mod.Error = FakeError
    mod.errors = types.SimpleNamespace(UniqueViolation=FakeUniqueViolation)
    monkeypatch.setitem(sys.modules, "psycopg", mod)
    return conns, mod


# --- is_pg_url ----------------------------------------------------------------


def test_is_pg_url_accepts_both_prefixes():
    assert is_pg_url("postgres://u:p@h/db") is True
    assert is_pg_url("postgresql://h/db") is True
    assert is_pg_url("postgresql://") is True


def test_is_pg_url_rejects_non_pg_and_non_strings():
    assert is_pg_url(None) is False
    assert is_pg_url(123) is False
    assert is_pg_url("sqlite:///x") is False
    assert is_pg_url(":memory:") is False


# --- display_target -----------------------------------------------------------


def test_display_target_redacts_password_but_keeps_user():
    assert display_target("postgres://alice:secret@h/db") == "postgres://alice:***@h:5432/db"
    assert (
        display_target("postgres://alice:secret@h:6000/db?sslmode=require")
        == "postgres://alice:***@h:6000/db"
    )


def test_display_target_keeps_user_without_password():
    assert display_target("postgres://alice@h/db") == "postgres://alice@h:5432/db"


def test_display_target_adds_default_port_and_no_auth_when_absent():
    assert display_target("postgresql://h/db") == "postgresql://h:5432/db"


def test_display_target_passes_non_pg_through():
    assert display_target("local.db") == "local.db"
    assert display_target(":memory:") == ":memory:"
    assert display_target(123) == "123"


# --- _strip_semi / _top_comma / _fix_round ------------------------------------


def test_strip_semi_trims_space_and_trailing_semicolon():
    assert _strip_semi("  SELECT 1 ;  ") == "SELECT 1"
    assert _strip_semi("SELECT 1;") == "SELECT 1"


def test_top_comma_only_counts_top_level():
    assert _top_comma("a, b") == 1
    assert _top_comma("a(b,c)") == -1
    assert _top_comma("") == -1
    assert _top_comma("f(a,b), c") == 6


def test_fix_round_wraps_args_in_numeric_cast():
    assert _fix_round("ROUND(x)") == "ROUND(CAST(x AS numeric))"
    assert _fix_round("ROUND(x, 2)") == "ROUND(CAST(x AS numeric), 2)"
    assert (
        _fix_round("SELECT ROUND(SUM(cost), 2) FROM t")
        == "SELECT ROUND(CAST(SUM(cost) AS numeric), 2) FROM t"
    )


# --- _translate ---------------------------------------------------------------


def test_translate_pragma_is_noop():
    assert _translate("PRAGMA journal_mode=WAL") is None
    assert _translate("  pragma busy_timeout=5000;") is None


def test_translate_begin_forms_collapse_to_begin():
    assert _translate("BEGIN") == "BEGIN"
    assert _translate("BEGIN IMMEDIATE") == "BEGIN"


def test_translate_insert_or_ignore_adds_do_nothing():
    sql = "INSERT OR IGNORE INTO t (a) VALUES (?)"
    assert _translate(sql) == "INSERT INTO t (a) VALUES (%s) ON CONFLICT DO NOTHING"


def test_translate_insert_or_replace_known_table_uses_conflict_clause():
    sql = "INSERT OR REPLACE INTO cache (k, ts, response) VALUES (?, ?, ?)"
    assert _translate(sql) == (
        "INSERT INTO cache (k, ts, response) VALUES (%s, %s, %s) "
        "ON CONFLICT (key) DO UPDATE SET ts = EXCLUDED.ts, response = EXCLUDED.response"
    )


def test_translate_insert_or_replace_unknown_table_falls_back():
    sql = "INSERT OR REPLACE INTO t (a) VALUES (?)"
    assert _translate(sql) == "INSERT INTO t (a) VALUES (%s) ON CONFLICT DO NOTHING"


def test_translate_datetime_and_date_unixepoch():
    assert _translate("SELECT datetime(ts,'unixepoch')") == "SELECT to_timestamp(ts)"
    assert _translate("SELECT date(ts,'unixepoch')") == (
        "SELECT to_char(to_timestamp(ts), 'YYYY-MM-DD')"
    )


def test_translate_rewrites_round_calls():
    assert _translate("SELECT ROUND(cost) FROM t") == "SELECT ROUND(CAST(cost AS numeric)) FROM t"
    assert _translate("SELECT a, ROUND(b) FROM t") == ("SELECT a, ROUND(CAST(b AS numeric)) FROM t")


def test_translate_replaces_qmark_placeholders():
    assert _translate("SELECT * FROM t WHERE a=?") == "SELECT * FROM t WHERE a=%s"


def test_translate_replaces_rowid_with_ctid():
    assert _translate("SELECT MAX(rowid) FROM t") == "SELECT MAX(ctid) FROM t"


# --- _ProxyCursor / _DummyCursor ----------------------------------------------


def test_proxy_cursor_delegates_and_passes_attributes_through():
    fake = FakeCursor(None)
    fake.rowcount = 5
    proxy = _ProxyCursor(fake, lastrowid=42)
    assert proxy.rowcount == 5
    assert proxy.lastrowid == 42
    assert proxy.fetchone() == (7,)
    assert proxy.fetchall() == [(7,)]
    assert list(proxy) == [(7,), (8,)]
    assert proxy.description == ("n",)


def test_proxy_cursor_lastrowid_defaults_to_none():
    assert _ProxyCursor(FakeCursor(None)).lastrowid is None


def test_dummy_cursor_is_empty():
    cur = _DummyCursor()
    assert cur.rowcount == 0
    assert cur.lastrowid is None
    assert cur.fetchone() is None
    assert cur.fetchall() == []
    assert list(cur) == []


# --- PgConnection through a fake psycopg --------------------------------------


def test_pg_connection_constructs_without_touching_a_server(monkeypatch):
    conns, _ = _install_fake_psycopg(monkeypatch)
    pg = PgConnection("postgres://u:p@h/db")
    assert isinstance(pg, PgConnection)
    assert conns[0].url == "postgres://u:p@h/db"


def test_pg_connection_without_psycopg_raises_install_hint(monkeypatch):
    monkeypatch.setitem(sys.modules, "psycopg", None)
    with pytest.raises(ImportError, match=r"foreman\[postgres\]"):
        PgConnection("postgres://h/db")


def test_pg_execute_pragma_returns_dummy_cursor_without_a_cursor(monkeypatch):
    conns, _ = _install_fake_psycopg(monkeypatch)
    pg = PgConnection("postgres://u@h/db")
    cur = pg.execute("PRAGMA journal_mode=WAL")
    assert isinstance(cur, _DummyCursor)
    assert cur.fetchone() is None
    assert conns[0].cursors == []


def test_pg_execute_select_returns_proxy_cursor(monkeypatch):
    conns, _ = _install_fake_psycopg(monkeypatch)
    pg = PgConnection("postgres://u@h/db")
    cur = pg.execute("SELECT 1")
    assert isinstance(cur, _ProxyCursor)
    assert cur.fetchone() == (7,)
    assert cur.fetchall() == [(7,)]
    assert list(cur) == [(7,), (8,)]
    assert conns[0].cursors[0].executed == [("SELECT 1", ())]


def test_pg_execute_serial_table_returns_id(monkeypatch):
    conns, _ = _install_fake_psycopg(monkeypatch)
    pg = PgConnection("postgres://u@h/db")
    cur = pg.execute("INSERT INTO llm_calls (a) VALUES (?)")
    assert isinstance(cur, _ProxyCursor)
    assert cur.lastrowid == 7
    assert conns[0].cursors[0].executed == [
        ("INSERT INTO llm_calls (a) VALUES (%s) RETURNING id", ())
    ]


def test_pg_execute_non_serial_insert_has_no_lastrowid(monkeypatch):
    conns, _ = _install_fake_psycopg(monkeypatch)
    pg = PgConnection("postgres://u@h/db")
    cur = pg.execute("INSERT INTO steps (a) VALUES (?)")
    assert cur.lastrowid is None
    assert conns[0].cursors[0].executed == [("INSERT INTO steps (a) VALUES (%s)", ())]


def test_pg_executemany_delegates(monkeypatch):
    conns, _ = _install_fake_psycopg(monkeypatch)
    pg = PgConnection("postgres://u@h/db")
    cur = pg.executemany("INSERT INTO cache (k) VALUES (?)", [(1,), (2,)])
    assert isinstance(cur, _ProxyCursor)
    assert conns[0].cursors[0].executed == [("INSERT INTO cache (k) VALUES (%s)", [(1,), (2,)])]


def test_pg_executemany_pragma_returns_dummy_cursor(monkeypatch):
    conns, _ = _install_fake_psycopg(monkeypatch)
    pg = PgConnection("postgres://u@h/db")
    cur = pg.executemany("PRAGMA journal_mode=WAL", [()])
    assert isinstance(cur, _DummyCursor)
    assert conns[0].cursors == []


def test_pg_executescript_skips_fts_and_rewrites_sqlite_ddl(monkeypatch):
    conns, _ = _install_fake_psycopg(monkeypatch)
    pg = PgConnection("postgres://u@h/db")
    script = (
        "CREATE VIRTUAL TABLE IF NOT EXISTS mem_fts USING fts5(text);\n"
        "CREATE TRIGGER mem_ai AFTER INSERT ON mem_chunks BEGIN\n"
        "  INSERT INTO mem_fts(rowid, text) VALUES (new.rowid, new.text);\n"
        "END;\n"
        "CREATE TABLE IF NOT EXISTS x (id INTEGER PRIMARY KEY, score REAL);\n"
    )
    out = pg.executescript(script)
    sqls = [sql for cur in conns[0].cursors for sql, _ in cur.executed]
    assert out is not None
    assert sqls == ["CREATE TABLE IF NOT EXISTS x (id SERIAL PRIMARY KEY, score DOUBLE PRECISION)"]
    assert all("VIRTUAL TABLE" not in s.upper() for s in sqls)
    assert all("TRIGGER" not in s.upper() for s in sqls)
    assert conns[0].commits == 1


def test_pg_commit_rollback_close_delegate(monkeypatch):
    conns, _ = _install_fake_psycopg(monkeypatch)
    pg = PgConnection("postgres://u@h/db")
    pg.commit()
    pg.rollback()
    pg.close()
    assert (conns[0].commits, conns[0].rollbacks, conns[0].closes) == (1, 1, 1)


def test_pg_rollback_swallows_errors(monkeypatch):
    conns, _ = _install_fake_psycopg(monkeypatch)
    pg = PgConnection("postgres://u@h/db")

    def boom():
        raise RuntimeError("already rolled back")

    conns[0].rollback = boom
    pg.rollback()  # must not raise


def test_pg_context_manager_commits_and_closes(monkeypatch):
    conns, _ = _install_fake_psycopg(monkeypatch)
    with PgConnection("postgres://u@h/db") as pg:
        assert isinstance(pg, PgConnection)
        assert conns[0].closes == 0
    assert conns[0].commits == 1
    assert conns[0].closes == 1


def test_pg_clone_opens_a_second_connection(monkeypatch):
    conns, _ = _install_fake_psycopg(monkeypatch)
    pg = PgConnection("postgres://u@h/db")
    clone = pg.clone()
    assert isinstance(clone, PgConnection)
    assert clone is not pg
    assert [c.url for c in conns] == ["postgres://u@h/db", "postgres://u@h/db"]


def test_pg_execute_translates_unique_violation_to_integrity_error(monkeypatch):
    conns, mod = _install_fake_psycopg(monkeypatch)
    pg = PgConnection("postgres://u@h/db")
    conns[0].fail = mod.errors.UniqueViolation("duplicate key")
    with pytest.raises(sqlite3.IntegrityError, match="duplicate key"):
        pg.execute("SELECT 1")
    assert conns[0].rollbacks == 1


def test_pg_execute_translates_generic_error_to_operational_error(monkeypatch):
    conns, mod = _install_fake_psycopg(monkeypatch)
    pg = PgConnection("postgres://u@h/db")
    conns[0].fail = mod.Error("connection lost")
    with pytest.raises(sqlite3.OperationalError, match="connection lost"):
        pg.execute("SELECT 1")
    assert conns[0].rollbacks == 1


def test_connect_db_routes_plain_targets_to_sqlite():
    conn = connect_db(":memory:")
    try:
        assert conn.execute("SELECT 1").fetchone() == (1,)
    finally:
        conn.close()


def test_connect_db_routes_pg_urls_to_pg_connection(monkeypatch):
    conns, _ = _install_fake_psycopg(monkeypatch)
    conn = connect_db("postgres://u@h/db")
    assert isinstance(conn, PgConnection)
    assert len(conns) == 1
