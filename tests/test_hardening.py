"""Login bound to the browser, parallel MCP calls, and one-line CLI errors."""

import http.client
import json
import os
import random
import re
import threading
import time
import urllib.parse
from types import SimpleNamespace

import pytest
from test_auth import http_req, start_provider
from test_postgres import pg_url as _pg_url

from foreman import auth, cli, dashboard
from foreman import policy as pol
from foreman.commands import common
from foreman.config import Config
from foreman.errors import DatabaseUnavailable
from foreman.events import Tool
from foreman.mcp_server import Server, serve_http
from foreman.memory import DROP_OLD, Memory
from foreman.runtime import Runtime
from foreman.store import Store


def _start(httpd):
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    return httpd.server_address[1]


# --- OIDC login ------------------------------------------------------------------------


@pytest.fixture
def login(tmp_path):
    provider, state = start_provider()
    app = dashboard.App(tmp_path / "f.db", tmp_path, oidc=auth.OIDC(state["issuer"], "foreman"))
    httpd = dashboard.serve(app, 0)
    port = _start(httpd)

    def begin(headers=None):
        """Returns (login cookie, callback path) for a sign-in started by one browser."""
        _, hdrs, _ = http_req(port, "GET", "/auth/login", headers=headers)
        authz = urllib.parse.urlparse(hdrs["location"])
        _, back, _ = http_req(provider.server_address[1], "GET", f"{authz.path}?{authz.query}")
        cb = urllib.parse.urlparse(back["location"])
        return hdrs.get("set-cookie", ""), f"{cb.path}?{cb.query}"

    yield SimpleNamespace(app=app, port=port, begin=begin)
    for server in (httpd, provider):
        server.shutdown()
        server.server_close()


def _value(set_cookie):
    return set_cookie.split(";", 1)[0]


def test_login_cannot_be_finished_in_another_browser(login):
    _, attacker_callback = login.begin()
    victim_cookie, _ = login.begin()
    for headers in ({}, {"Cookie": _value(victim_cookie)}, {"Cookie": "foreman_login=x"}):
        _, callback = login.begin()
        status, hdrs, body = http_req(login.port, "GET", callback, headers=headers)
        assert status == 400 and "set-cookie" not in hdrs
        assert "this browser" in json.loads(body)["error"]
    assert http_req(login.port, "GET", attacker_callback)[0] == 400


def test_login_works_in_the_browser_that_started_it(login):
    cookie, callback = login.begin()
    assert "httponly" in cookie.lower() and "samesite=lax" in cookie.lower()
    status, hdrs, _ = http_req(login.port, "GET", callback, headers={"Cookie": _value(cookie)})
    assert status == 302 and hdrs["set-cookie"].startswith("foreman_session=")


def test_two_login_tabs_in_one_browser_both_work(login):
    first, callback_1 = login.begin()
    second, callback_2 = login.begin({"Cookie": _value(first)})
    jar = {"Cookie": _value(second)}  # the browser keeps the latest value only
    assert http_req(login.port, "GET", callback_1, headers=jar)[0] == 302
    assert http_req(login.port, "GET", callback_2, headers=jar)[0] == 302


def test_login_cookie_is_secure_behind_https(login):
    cookie, _ = login.begin({"X-Forwarded-Proto": "https"})
    assert "; secure" in cookie.lower()


def test_login_moves_to_the_callback_host_first(login):
    """A cookie set on localhost is not sent to a callback on 127.0.0.1."""
    login.app.oidc.redirect_uri = f"http://127.0.0.1:{login.port}/auth/callback"
    status, hdrs, _ = http_req(
        login.port, "GET", "/auth/login", headers={"Host": f"localhost:{login.port}"}
    )
    assert status == 302
    assert hdrs["location"] == f"http://127.0.0.1:{login.port}/auth/login?moved=1"
    # a proxy that rewrites Host never matches: go on instead of redirecting forever
    status, hdrs, _ = http_req(
        login.port, "GET", "/auth/login?moved=1", headers={"Host": f"localhost:{login.port}"}
    )
    assert status == 302 and hdrs["location"].startswith(login.app.oidc.issuer)


# --- parallel MCP calls ------------------------------------------------------------------


def _rpc(port, name, args=None):
    body = json.dumps(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": name, "arguments": args or {}},
        }
    )
    status, _, data = http_req(port, "POST", "/mcp", {"Content-Type": "application/json"}, body)
    assert status == 200
    return json.loads(data)["result"]


@pytest.fixture(params=["sqlite", "postgres"])
def mcp(request, tmp_path):
    """The HTTP server wired the way the commands wire it, with two test tools."""
    target = str(tmp_path / "f.db")
    if request.param == "postgres":
        target = request.getfixturevalue("pg_url")
    both = threading.Barrier(2)

    def meet() -> str:
        both.wait(timeout=5)  # only returns if two calls are running at once
        return "met"

    tools = [
        Tool("meet", "", {"type": "object"}, meet),
        Tool("write_x", "", {"type": "object"}, lambda: "wrote", writes=True),
    ]
    conn = SimpleNamespace(name="t", available=lambda: (True, ""), tools=lambda: tools)
    cfg = (
        Config(db_url=target) if request.param == "postgres" else SimpleNamespace(db_target=target)
    )
    with Store(target) as store:
        srv = Server(tools, Runtime(store.db), pol.Policy())
        srv.open_call = common._mcp_calls(cfg, [conn], pol.Policy())
        auth.AuthStore.ensure_schema(store.db)
        httpd = serve_http(srv, "127.0.0.1", 0, None, auth.AuthStore(store.db))
        yield SimpleNamespace(port=httpd.server_address[1], store=store, target=target)
        httpd.shutdown()
        httpd.server_close()


@pytest.fixture
def pg_url():
    if not os.environ.get("FOREMAN_TEST_PG_URL"):
        pytest.skip("FOREMAN_TEST_PG_URL not set")
    yield from _pg_url.__wrapped__()


def test_a_slow_mcp_call_does_not_block_the_others(mcp):
    out = []
    threads = [
        threading.Thread(target=lambda: out.append(_rpc(mcp.port, "meet"))) for _ in range(2)
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join(15)
    assert [r["content"][0]["text"] for r in out] == ["met", "met"]
    assert not any(r["isError"] for r in out)


def test_parallel_writes_each_wait_for_their_own_approval(mcp):
    out = []
    threads = [
        threading.Thread(target=lambda: out.append(_rpc(mcp.port, "write_x"))) for _ in range(12)
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)
    texts = [r["content"][0]["text"] for r in out]
    ids = {re.match(r"Pending approval #(\d+) \(run (\w+)\)", t).groups() for t in texts}
    with Store(mcp.target) as s:
        pending = {(str(a), rid) for a, rid, *_ in Runtime(s.db).pending_approvals()}
    assert len(ids) == 12 and ids == pending


def test_a_database_outage_is_reported_to_the_client(tmp_path):
    def down():
        raise DatabaseUnavailable("cannot connect to postgresql://db")

    with Store(str(tmp_path / "f.db")) as store:
        srv = Server([], Runtime(store.db), pol.Policy())
        srv.open_call = down
        httpd = serve_http(srv, "127.0.0.1", 0)
        body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping"})
        status, _, data = http_req(httpd.server_address[1], "POST", "/mcp", {}, body)
        httpd.shutdown()
        httpd.server_close()
    assert status == 500 and "cannot connect" in json.loads(data)["error"]["message"]


def test_an_expired_session_always_gets_its_404(tmp_path):
    with Store(str(tmp_path / "f.db")) as store:
        httpd = serve_http(Server([], Runtime(store.db), pol.Policy()), "127.0.0.1", 0)
        seen = set()
        for _ in range(10):
            conn = http.client.HTTPConnection("127.0.0.1", httpd.server_address[1], timeout=5)
            conn.putrequest("POST", "/mcp")
            conn.putheader("Content-Length", "60")
            conn.putheader("Mcp-Session-Id", "expired")
            conn.endheaders()
            time.sleep(0.03)  # the body arrives late, as it can on a busy machine
            conn.send(b"x" * 60)
            seen.add(conn.getresponse().status)
            conn.close()
        httpd.shutdown()
        httpd.server_close()
    assert seen == {404}


def test_connections_racing_to_create_the_postgres_schema(pg_url):
    errors = []

    def open_all():
        try:
            with Store(pg_url) as s:
                Runtime(s.db)
                auth.AuthStore.ensure_schema(s.db)
                Memory(s.db).stats()
        except Exception as e:  # noqa: BLE001
            errors.append(e)

    threads = [threading.Thread(target=open_all) for _ in range(10)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)
    assert errors == []


def test_running_mcp_calls_are_capped(tmp_path):
    from foreman import mcp_server

    running, peak, lock = 0, 0, threading.Lock()

    def slow() -> str:
        nonlocal running, peak
        with lock:
            running += 1
            peak = max(peak, running)
        time.sleep(0.1)
        with lock:
            running -= 1
        return "ok"

    tools = [Tool("slow", "", {"type": "object"}, slow)]
    conn = SimpleNamespace(name="t", available=lambda: (True, ""), tools=lambda: tools)
    target = str(tmp_path / "f.db")
    with Store(target) as store:
        srv = Server(tools, Runtime(store.db), pol.Policy())
        srv.open_call = common._mcp_calls(SimpleNamespace(db_target=target), [conn], pol.Policy())
        httpd = serve_http(srv, "127.0.0.1", 0)
        port = httpd.server_address[1]
        threads = [threading.Thread(target=_rpc, args=(port, "slow")) for _ in range(20)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(30)
        httpd.shutdown()
        httpd.server_close()
    assert 1 < peak <= mcp_server.MAX_PARALLEL_CALLS


def test_opening_memory_does_not_wait_for_a_writer(tmp_path):
    """Every MCP call opens memory; that must not need the write lock."""
    target = str(tmp_path / "f.db")
    with Store(target) as a:
        Runtime(a.db)  # turns on WAL, as every command does
        Memory(a.db)
        a.db.execute("BEGIN IMMEDIATE")
        with Store(target) as b:
            b.db.execute("PRAGMA busy_timeout = 0")
            assert Memory(b.db).stats()["chunks"] == 0
        a.db.rollback()


def test_connections_racing_to_create_the_memory_index(tmp_path):
    """Half-created tables were taken for an old index and dropped under the creator."""
    target, errors = str(tmp_path / "f.db"), []
    with Store(target) as s:
        Runtime(s.db)

    def open_memory():
        try:
            with Store(target) as s:
                # pause before every statement, so that the threads interleave
                s.db.set_trace_callback(lambda sql: time.sleep(random.random() * 0.005))
                Memory(s.db).stats()
        except Exception as e:  # noqa: BLE001
            errors.append(e)

    for _ in range(4):
        threads = [threading.Thread(target=open_memory) for _ in range(10)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(30)
        with Store(target) as s:  # back to "never indexed" for the next round
            s.db.executescript(DROP_OLD + "DROP TABLE mem_meta;")
    assert errors == []


def test_parallel_screenshots_get_their_own_file(tmp_path, monkeypatch):
    from foreman.connectors.browser import BrowserConnector

    monkeypatch.setenv("FOREMAN_HOME", str(tmp_path))
    b = BrowserConnector()
    monkeypatch.setattr(b, "_with_page", lambda url, fn: None)
    assert len({b.screenshot("http://x") for _ in range(20)}) == 20


# --- CLI errors --------------------------------------------------------------------------


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("FOREMAN_HOME", str(tmp_path))
    return tmp_path


@pytest.mark.parametrize(
    "argv, message",
    [
        (["approve", "999"], "error: no approval 999\n"),
        (["deny", "999"], "error: no approval 999\n"),
        (["show", "nope"], "error: no run nope\n"),
        (["resume", "nope"], "error: no run nope\n"),
    ],
)
def test_unknown_ids_are_a_one_line_error(home, capsys, argv, message):
    assert cli.main(argv) == 1
    assert capsys.readouterr().err == message


def test_deciding_twice_is_a_one_line_error(home, capsys):
    with Store(home / "foreman.db") as s:
        rt = Runtime(s.db)
        rt.execute(rt.create("x", ""), lambda ctx: str(ctx.approval("t", {})))
    assert cli.main(["approve", "1"]) == 0
    capsys.readouterr()
    assert cli.main(["deny", "1"]) == 1
    assert capsys.readouterr().err == "error: approval 1 already approved\n"


def test_approving_a_proxy_run_with_resume_explains_what_to_do(home, capsys):
    with Store(home / "foreman.db") as s:
        rt = Runtime(s.db)
        rt.execute(rt.create("mcp_proxy_tool", "{}"), lambda ctx: str(ctx.approval("t", {})))
    assert cli.main(["approve", "1", "--resume"]) == 1
    err = capsys.readouterr().err
    assert err.startswith("error: run ") and "foreman proxy" in err and err.count("\n") == 1


@pytest.mark.parametrize("name", ["config.toml", "policy.toml"])
def test_a_broken_toml_file_is_named(home, capsys, name):
    (home / name).write_text("a = = 1", encoding="utf-8")
    argv = ["runs"] if name == "config.toml" else ["mcp"]
    assert cli.main(argv) == 1
    err = capsys.readouterr().err
    assert err.startswith(f"error: {home / name}: ") and err.count("\n") == 1


def test_an_invalid_policy_value_names_the_file(home, capsys):
    (home / "policy.toml").write_text('[tools]\ngit_log = "maybe"', encoding="utf-8")
    assert cli.main(["mcp"]) == 1
    assert capsys.readouterr().err.startswith(f"error: {home / 'policy.toml'}: ")


def test_a_missing_attachment_is_a_one_line_error(home, capsys):
    assert cli.main(["do", "goal", "--file", str(home / "no.md")]) == 1
    err = capsys.readouterr().err
    assert err.startswith("error: ") and "no.md" in err and err.count("\n") == 1


def test_an_unreachable_postgres_is_a_one_line_error(home, capsys, monkeypatch):
    pytest.importorskip("psycopg")
    monkeypatch.setenv("FOREMAN_DB_URL", "postgresql://u:s3cret@127.0.0.1:1/db")
    assert cli.main(["runs"]) == 1
    err = capsys.readouterr().err
    assert err.startswith("error: cannot connect to postgresql://u:***@127.0.0.1:1/db")
    assert "s3cret" not in err and err.count("\n") == 1


def test_bugs_still_show_a_traceback(home, monkeypatch):
    monkeypatch.setattr(Runtime, "list", lambda self, n: {}["bug"])
    with pytest.raises(KeyError):
        cli.main(["runs"])
