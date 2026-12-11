import http.client
import json
import sqlite3
import threading
import time

import pytest

from foreman import dashboard
from foreman import policy as pol
from foreman.events import Tool
from foreman.mcp_server import MCP_TOOL_AGENT, tool_body
from foreman.runtime import Runtime
from foreman.store import Store

XSS = '<img src=x onerror="window.pwned=1">'


@pytest.fixture
def env(tmp_path):
    """A DB with: one done run carrying an XSS payload, one write waiting for approval,
    some LLM spend; and a live dashboard whose approve-hook really resumes the run."""
    db = tmp_path / "f.db"
    written = []
    tool = Tool(
        "write_x", "", {"type": "object"}, lambda v: written.append(v) or "wrote", writes=True
    )
    with Store(db) as s:
        s.log_call(
            provider="openrouter",
            model="m",
            ok=1,
            latency_ms=900,
            prompt_tokens=10,
            completion_tokens=5,
            cost_usd=0.0021,
            cached=0,
        )
        rt = Runtime(s.db)
        rid_x = rt.create("ask", XSS)
        rt.execute(rid_x, lambda ctx: XSS)
        args = {"v": "hello"}
        rid_w = rt.create(MCP_TOOL_AGENT, json.dumps({"tool": "write_x", "args": args}))
        rt.execute(rid_w, tool_body(tool, args, pol.Policy()))

    def on_approved(rid):
        c = sqlite3.connect(db)
        try:
            spec = json.loads(Runtime(c).get(rid).input)
            Runtime(c).execute(rid, tool_body(tool, spec["args"], pol.Policy()))
        finally:
            c.close()

    app = dashboard.App(db, tmp_path, on_approved)
    httpd = dashboard.serve(app, 0)
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    port = httpd.server_address[1]
    yield {"app": app, "port": port, "written": written, "rid_w": rid_w, "rid_x": rid_x, "db": db}
    httpd.shutdown()
    httpd.server_close()


def req(env, method, path, body=None, token=True, host=None, ctype="application/json"):
    c = http.client.HTTPConnection("127.0.0.1", env["port"], timeout=10)
    h = {"Host": host or f"127.0.0.1:{env['port']}"}
    if token:
        h["X-Foreman-Token"] = env["app"].token
    if body is not None:
        h["Content-Type"] = ctype
    c.request(method, path, body=json.dumps(body) if body is not None else None, headers=h)
    r = c.getresponse()
    data = r.read()
    c.close()
    return r.status, (
        json.loads(data) if r.getheader("Content-Type", "").startswith("application/json") else data
    )


# --- security guards ---------------------------------------------------------------


def test_rejects_foreign_host_dns_rebinding(env):
    assert req(env, "GET", "/api/summary", host="evil.example:80")[0] == 421


def test_api_requires_token(env):
    assert req(env, "GET", "/api/runs", token=False)[0] == 403
    assert req(env, "POST", "/api/approvals/1", {"approve": True}, token=False)[0] == 403


def test_non_ascii_token_is_rejected_not_dropped(env):
    # compare_digest(str, str) raises on non-ASCII, so this used to kill the handler
    c = http.client.HTTPConnection("127.0.0.1", env["port"], timeout=10)
    c.request(
        "GET", "/api/runs", headers={"Host": f"127.0.0.1:{env['port']}", "X-Foreman-Token": "tökén"}
    )
    assert c.getresponse().status == 403
    c.close()


def test_post_requires_json_content_type(env):
    # a cross-site <form> can only send form/text types; it can't set the token header either
    assert req(env, "POST", "/api/approvals/1", {"approve": True}, ctype="text/plain")[0] == 415


def test_page_embeds_token_and_sends_security_headers(env):
    c = http.client.HTTPConnection("127.0.0.1", env["port"], timeout=10)
    c.request("GET", "/", headers={"Host": f"localhost:{env['port']}"})
    r = c.getresponse()
    html = r.read().decode()
    assert env["app"].token in html and "frame-ancestors 'none'" in r.getheader(
        "Content-Security-Policy"
    )
    assert r.getheader("Access-Control-Allow-Origin") is None
    c.close()


def test_csp_has_no_unsafe_inline(env):
    c = http.client.HTTPConnection("127.0.0.1", env["port"], timeout=10)
    c.request("GET", "/", headers={"Host": f"localhost:{env['port']}"})
    r = c.getresponse()
    csp = r.getheader("Content-Security-Policy") or ""
    assert "'unsafe-inline'" not in csp
    assert "script-src 'self'" in csp and "style-src 'self'" in csp
    assert "frame-ancestors 'none'" in csp
    c.close()


def test_static_assets_are_served(env):
    port = env["port"]
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    c.request("GET", "/static/dashboard.css", headers={"Host": f"localhost:{port}"})
    r = c.getresponse()
    assert r.status == 200 and r.getheader("Content-Type") == "text/css"
    assert b":root" in r.read()
    c.close()

    c = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    c.request("GET", "/static/dashboard.js", headers={"Host": f"localhost:{port}"})
    r = c.getresponse()
    assert r.status == 200 and r.getheader("Content-Type") == "application/javascript"
    assert b"const TOKEN" in r.read()
    c.close()


# --- API ---------------------------------------------------------------------------


def test_summary_runs_spend(env):
    code, s = req(env, "GET", "/api/summary")
    assert code == 200 and s["pending"] == 1 and s["spend_7d"] == 0.0021 and s["p50_ms"] == 900
    code, runs = req(env, "GET", "/api/runs")
    assert {r["id"] for r in runs} == {env["rid_w"], env["rid_x"]}
    spend = req(env, "GET", "/api/spend")[1]
    assert len(spend) == 14 and spend[-1]["cost"] == 0.0021


def test_spend_owner_scoped(tmp_path):
    """Spend must only surface a run owner's own LLM calls on a shared deployment."""
    db = tmp_path / "f.db"
    with Store(db) as s:
        rt = Runtime(s.db)
        for owner, cost in (("alice", 0.01), ("bob", 0.02)):
            rid = rt.create("ask", "q")
            s.db.execute("INSERT INTO run_owners (run_id, owner) VALUES (?, ?)", (rid, owner))
            s.log_call(
                run_id=rid,
                provider="openrouter",
                model="m",
                ok=1,
                latency_ms=100,
                prompt_tokens=100,
                completion_tokens=50,
                cost_usd=cost,
                cached=0,
            )
        # a call with no run attribution: visible in local mode, never in owner-scoped mode
        s.log_call(
            provider="openrouter",
            model="m",
            ok=1,
            latency_ms=100,
            prompt_tokens=100,
            completion_tokens=50,
            cost_usd=0.09,
            cached=0,
        )
        s.db.commit()

    app = dashboard.App(db, tmp_path, lambda rid: None)
    assert sum(d["cost"] for d in app.spend(user_sub="alice")) == 0.01
    assert sum(d["cost"] for d in app.spend(user_sub="bob")) == 0.02
    # local/single-user mode (user_sub=None) still returns everything for backward compat
    assert sum(d["cost"] for d in app.spend(user_sub=None)) == 0.12


def test_eval_history_owner_scoped(tmp_path):
    """Eval history must only surface an owner's own entries on a shared deployment."""
    (tmp_path / "eval_history.jsonl").write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "ts": "2026-12-01",
                        "pass_rate": 0.5,
                        "per_agent": {},
                        "prompt": "p1",
                        "sub": "alice",
                    }
                ),
                json.dumps(
                    {
                        "ts": "2026-12-02",
                        "pass_rate": 0.9,
                        "per_agent": {},
                        "prompt": "p2",
                        "sub": "bob",
                    }
                ),
                json.dumps(
                    {"ts": "2026-12-03", "pass_rate": 1.0, "per_agent": {}, "prompt": "p3"}
                ),  # no sub
            ]
        ),
        encoding="utf-8",
    )
    app = dashboard.App(tmp_path / "f.db", tmp_path, lambda rid: None)
    assert [e["pass_rate"] for e in app.eval_history(user_sub="alice")] == [0.5]
    assert [e["pass_rate"] for e in app.eval_history(user_sub="bob")] == [0.9]
    # local/single-user mode returns every entry (no owner to scope by)
    assert [e["pass_rate"] for e in app.eval_history(user_sub=None)] == [0.5, 0.9, 1.0]


def test_run_detail_and_404(env):
    code, r = req(env, "GET", f"/api/runs/{env['rid_w']}")
    assert code == 200 and r["status"] == "waiting_approval"
    assert req(env, "GET", "/api/runs/nope")[0] == 404


def test_approve_resumes_run_once_and_double_decide_conflicts(env):
    aid = req(env, "GET", "/api/approvals")[1][0]["id"]
    code, body = req(env, "POST", f"/api/approvals/{aid}", {"approve": True})
    assert code == 200 and body["run_id"] == env["rid_w"]
    for _ in range(50):  # resume runs on a background thread
        if req(env, "GET", f"/api/runs/{env['rid_w']}")[1]["status"] == "done":
            break
        threading.Event().wait(0.05)
    assert env["written"] == ["hello"]
    assert req(env, "POST", f"/api/approvals/{aid}", {"approve": False})[0] == 409


def test_approve_waits_out_a_concurrent_writer(env):
    """A resume holds the write lock briefly; the approve must wait, not fail at once."""
    aid = req(env, "GET", "/api/approvals")[1][0]["id"]
    held = threading.Event()

    def hold():
        c = sqlite3.connect(env["db"], timeout=0)
        try:
            c.execute("BEGIN IMMEDIATE")
            held.set()
            time.sleep(0.3)
            c.commit()
        finally:
            c.close()

    t = threading.Thread(target=hold, daemon=True)
    t.start()
    assert held.wait(2)
    t0 = time.monotonic()
    code, body = req(env, "POST", f"/api/approvals/{aid}", {"approve": True})
    assert code == 200 and body["run_id"] == env["rid_w"]
    assert time.monotonic() - t0 >= 0.2  # it waited for the other writer
    t.join(5)
    for _ in range(100):
        if req(env, "GET", f"/api/runs/{env['rid_w']}")[1]["status"] == "done":
            break
        threading.Event().wait(0.05)
    assert env["written"] == ["hello"]


def test_locked_database_returns_json_instead_of_dropping_the_connection(env, monkeypatch):
    """An OperationalError in decide used to kill the handler and drop the connection."""
    aid = req(env, "GET", "/api/approvals")[1][0]["id"]

    def busy(self, *a, **k):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(Runtime, "decide", busy)
    code, body = req(env, "POST", f"/api/approvals/{aid}", {"approve": True})
    assert code == 503 and "database busy" in body["error"]


def test_sse_stream_emits_change(env):
    c = http.client.HTTPConnection("127.0.0.1", env["port"], timeout=10)
    c.request(
        "GET", f"/api/stream?t={env['app'].token}", headers={"Host": f"127.0.0.1:{env['port']}"}
    )
    r = c.getresponse()
    assert r.getheader("Content-Type") == "text/event-stream"
    assert r.readline() == b"event: change\n" and r.readline().startswith(b"data: ")
    c.close()


# --- real browser: render, XSS stays inert, click Approve --------------------------


def test_browser_renders_and_approves(env):
    pw = pytest.importorskip("playwright.sync_api")
    with pw.sync_playwright() as p:
        b = p.chromium.launch()
        try:
            page = b.new_page()
            errors = []
            page.on("pageerror", lambda e: errors.append(str(e)))
            page.goto(f"http://127.0.0.1:{env['port']}/")
            page.wait_for_selector("text=write_x")
            assert page.locator("#t-pending .v").inner_text() == "1"
            assert page.locator(f"td:has-text('{XSS}')").count() == 1  # shown as text
            assert page.evaluate("window.pwned") is None  # never executed
            page.get_by_role("button", name="Approve").click()
            page.wait_for_selector("text=Nothing waiting", timeout=10000)  # SSE refresh
            for _ in range(100):  # the resume runs on a background thread
                if env["written"] == ["hello"]:
                    break
                threading.Event().wait(0.05)
            assert env["written"] == ["hello"]
            page.locator(f"tr:has-text('{env['rid_w']}')").click()
            page.wait_for_selector("dialog[open] >> text=write_x")
            assert not errors, errors
        finally:
            b.close()
