import pytest

from foreman.db import (
    PgConnection,
    _fix_round,
    _top_comma,
    _translate,
    connect_db,
    display_target,
    is_pg_url,
)


def test_is_pg_url():
    assert is_pg_url("postgres://localhost/db")
    assert is_pg_url("postgresql://u:p@host:5432/db")
    assert not is_pg_url("foreman.db")
    assert not is_pg_url(":memory:")
    assert not is_pg_url(None)


def test_display_target_redacts_password():
    assert (
        display_target("postgres://alice:secret@db.example.com:5432/foreman")
        == "postgres://alice:***@db.example.com:5432/foreman"
    )
    assert (
        display_target("postgresql://db.example.com/foreman")
        == "postgresql://db.example.com:5432/foreman"
    )
    assert display_target("local.db") == "local.db"


def test_translate_pragma_is_noop():
    assert _translate("PRAGMA journal_mode=WAL") is None
    assert _translate("  pragma busy_timeout=5000;") is None


def test_translate_begin_immediate():
    assert _translate("BEGIN IMMEDIATE") == "BEGIN"
    assert _translate("BEGIN") == "BEGIN"


def test_translate_insert_or_ignore_and_placeholders():
    sql = "INSERT OR IGNORE INTO cache(key, ts, response) VALUES (?, ?, ?)"
    assert (
        _translate(sql)
        == "INSERT INTO cache(key, ts, response) VALUES (%s, %s, %s) ON CONFLICT DO NOTHING"
    )


def test_translate_insert_or_replace_known_table():
    sql = "INSERT OR REPLACE INTO cache(key, ts, response) VALUES (?, ?, ?)"
    out = _translate(sql)
    assert out.startswith("INSERT INTO cache(key, ts, response) VALUES (%s, %s, %s)")
    assert "ON CONFLICT (key) DO UPDATE SET ts = EXCLUDED.ts, response = EXCLUDED.response" in out


def test_translate_insert_or_replace_unknown_table_falls_back():
    sql = "INSERT OR REPLACE INTO other(id, v) VALUES (?, ?)"
    out = _translate(sql)
    assert out.endswith("ON CONFLICT DO NOTHING")


def test_translate_datetime_and_rowid():
    sql = "SELECT datetime(created_at,'unixepoch','localtime'), rowid FROM runs WHERE id=?"
    out = _translate(sql)
    assert "to_timestamp(created_at)" in out
    assert "ctid" in out
    assert "%s" in out
    assert "rowid" not in out.lower().split("ctid")[0] + "ctid"  # rowid replaced


def test_fix_round_casts_numeric():
    assert _fix_round("SELECT ROUND(cost_usd, 4)") == "SELECT ROUND(CAST(cost_usd AS numeric), 4)"
    assert _fix_round("SELECT ROUND(1+2)") == "SELECT ROUND(CAST(1+2 AS numeric))"


def test_top_comma_ignores_nested():
    assert _top_comma("a, b") == 1
    assert _top_comma("f(a,b), c") == 6
    assert _top_comma("nope") == -1


def test_connect_db_sqlite_memory():
    conn = connect_db(":memory:")
    try:
        row = conn.execute("select 1").fetchone()
        assert row == (1,)
    finally:
        conn.close()


def test_connect_db_sqlite_file(tmp_path):
    db = tmp_path / "t.db"
    conn = connect_db(str(db))
    try:
        conn.execute("create table t(x int)")
        conn.execute("insert into t(x) values (?)", (7,))
        conn.commit()
        assert conn.execute("select x from t").fetchone() == (7,)
    finally:
        conn.close()


def test_pg_connection_requires_psycopg(monkeypatch):
    real_import = __import__

    def fake_import(name, *a, **k):
        if name == "psycopg":
            raise ImportError("nope")
        return real_import(name, *a, **k)

    monkeypatch.setattr("builtins.__import__", fake_import)
    with pytest.raises(ImportError, match="foreman\\[postgres\\]"):
        PgConnection("postgres://localhost/db")


def test_pg_connection_executescript_skips_fts_and_commits(monkeypatch):
    class FakeCursor:
        def __init__(self):
            self.sqls = []
            self.rowcount = 0

        def execute(self, sql, params=()):
            self.sqls.append(sql)

        def executemany(self, sql, seq):
            self.sqls.append(sql)

        def fetchone(self):
            return None

        def fetchall(self):
            return []

    class FakeConn:
        def __init__(self):
            self.cur = FakeCursor()
            self.commits = 0
            self.closed = False

        def cursor(self):
            return self.cur

        def commit(self):
            self.commits += 1

        def rollback(self):
            pass

        def close(self):
            self.closed = True

    fake = FakeConn()
    errors = type("E", (), {"UniqueViolation": Exception})
    fake_psycopg = type(
        "P", (), {"connect": staticmethod(lambda url: fake), "errors": errors, "Error": Exception}
    )
    monkeypatch.setitem(__import__("sys").modules, "psycopg", fake_psycopg)
    monkeypatch.setitem(__import__("sys").modules, "psycopg.errors", fake_psycopg.errors)

    pg = PgConnection.__new__(PgConnection)
    pg._url = "postgres://localhost/db"
    pg._conn = fake

    pg.executescript(
        """
        CREATE VIRTUAL TABLE IF NOT EXISTS mem_fts USING fts5(text);
        CREATE TRIGGER mem_ai AFTER INSERT ON mem_chunks BEGIN
          INSERT INTO mem_fts(rowid, text) VALUES (new.rowid, new.text);
        END;
        CREATE TABLE IF NOT EXISTS x(id INTEGER PRIMARY KEY, score REAL);
        """
    )
    # FTS/trigger/mem_fts/END skipped; real table translated
    assert any("CREATE TABLE IF NOT EXISTS x" in s for s in fake.cur.sqls)
    assert all("VIRTUAL TABLE" not in s.upper() for s in fake.cur.sqls)
    assert all("TRIGGER" not in s.upper() for s in fake.cur.sqls)
    joined = "\n".join(fake.cur.sqls).upper()
    assert "SERIAL PRIMARY KEY" in joined
    assert "DOUBLE PRECISION" in joined
    assert fake.commits == 1
