from foreman.db import _translate


def test_translate_date_unixepoch_localtime_to_pg_text_date():
    sql = "SELECT date(ts,'unixepoch','localtime'), SUM(cost_usd) FROM llm_calls GROUP BY 1"
    out = _translate(sql)
    assert out == (
        "SELECT to_char(to_timestamp(ts), 'YYYY-MM-DD'), SUM(cost_usd) FROM llm_calls GROUP BY 1"
    )


def test_translate_qualified_max_rowid_coalesce():
    sql = (
        "SELECT COALESCE(MAX(s.rowid), 0) FROM steps s "
        "JOIN run_owners o ON o.run_id=s.run_id WHERE o.owner=?"
    )
    out = _translate(sql)
    assert out == (
        "SELECT COALESCE(MAX(s.ctid::text), '') FROM steps s "
        "JOIN run_owners o ON o.run_id=s.run_id WHERE o.owner=%s"
    )
