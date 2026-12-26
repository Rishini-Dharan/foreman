"""Findings of the third self-review that need Postgres."""

import os
import time
from datetime import datetime

import pytest
from test_second_review_pg import pg_url  # noqa: F401 - fixture

pytestmark = pytest.mark.skipif(
    not os.environ.get("FOREMAN_TEST_PG_URL"), reason="FOREMAN_TEST_PG_URL not set"
)


def test_spend_is_shown_on_the_local_day_whatever_the_servers_time_zone(pg_url, tmp_path):  # noqa: F811
    from foreman.dashboard import App

    app = App(pg_url, tmp_path)
    today = datetime.now().replace(hour=0, minute=1, second=0, microsecond=0).timestamp()
    if time.time() < today:
        pytest.skip("just past midnight")
    connect = app._open

    def far_away():
        db = connect()
        db.execute("SET TIME ZONE INTERVAL '-14:00' HOUR TO MINUTE")
        return db

    with app.connect() as c:
        for ts, cost in ((today, 1.0), (today - 120, 2.0)):
            c.execute(
                "INSERT INTO llm_calls (ts,provider,ok,cost_usd,cached) VALUES (?,?,?,?,?)",
                (ts, "p", 1, cost, 0),
            )
    app._open = far_away
    for owner_days in (app.spend(),):
        assert [d["cost"] for d in owner_days[-2:]] == [2.0, 1.0]
        assert owner_days[-1]["calls"] == 1
