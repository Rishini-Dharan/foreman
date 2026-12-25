"""Settling a write that a crash cut off, from the dashboard."""

from __future__ import annotations

import http.client
import json
import threading
import time

import pytest

from foreman import dashboard, demo, service
from foreman import policy as pol
from foreman.errors import CannotResume
from foreman.events import Tool
from foreman.mcp_server import MCP_TOOL_AGENT, tool_body
from foreman.runtime import ATTENTION, DONE, Runtime
from foreman.store import Store


class Killed(BaseException):
    pass


@pytest.fixture
def env(tmp_path):
    db, sent = tmp_path / "f.db", []

    def crash(v):
        raise Killed

    def tool(fn):
        return Tool("post_x", "", {"type": "object"}, fn, writes=True)

    allow = pol.Policy(tools={"post_x": "allow"})

    def interrupted(owner=None):
        with Store(db) as s:
            rt, args = Runtime(s.db), {"v": "hi"}
            rid = rt.create(
                MCP_TOOL_AGENT, json.dumps({"tool": "post_x", "args": args}), owner=owner
            )
            with pytest.raises(Killed):
                rt.execute(rid, tool_body(tool(crash), args, allow))
            assert rt.execute(rid, tool_body(tool(crash), args, allow)).status == ATTENTION
            return rid

    def resume(rid):
        with Store(db) as s:
            service.resume_run(rid, [tool(lambda v: sent.append(v) or "ok")], None, s, allow)

    app = dashboard.App(db, tmp_path, resume)
    httpd = dashboard.serve(app, 0)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()

    def req(method, path, body=None, token=None):
        c = http.client.HTTPConnection("127.0.0.1", httpd.server_address[1], timeout=10)
        headers = {
            "X-Foreman-Token": app.token if token is None else token,
            "Content-Type": "application/json",
        }
        c.request(method, path, json.dumps(body) if body is not None else None, headers)
        r = c.getresponse()
        data = json.loads(r.read())
        c.close()
        return r.status, data

    def status(rid):
        with Store(db) as s:
            return Runtime(s.db).get(rid).status

    def wait_done(rid):
        for _ in range(200):
            if status(rid) == DONE:
                return True
            time.sleep(0.05)
        return False

    yield {
        "app": app,
        "req": req,
        "sent": sent,
        "new": interrupted,
        "done": wait_done,
        "db": db,
        "port": httpd.server_address[1],
    }
    httpd.shutdown()
    httpd.server_close()


def test_lists_the_interrupted_write(env):
    rid = env["new"]()
    status, rows = env["req"]("GET", "/api/interrupted")
    assert status == 200
    assert [(r["run_id"], r["tool"], r["args"]) for r in rows] == [(rid, "post_x", {"v": "hi"})]


@pytest.mark.parametrize(("answer", "sent"), [("yes", []), ("no", []), ("retry", ["hi"])])
def test_an_answer_settles_the_write_and_resumes_the_run(env, answer, sent):
    rid = env["new"]()
    assert env["req"]("POST", f"/api/interrupted/{rid}", {"answer": answer})[0] == 200
    assert env["done"](rid)
    assert env["sent"] == sent
    assert env["req"]("GET", "/api/interrupted")[1] == []


def test_a_second_answer_is_refused(env):
    rid = env["new"]()
    assert env["req"]("POST", f"/api/interrupted/{rid}", {"answer": "retry"})[0] == 200
    assert env["req"]("POST", f"/api/interrupted/{rid}", {"answer": "retry"})[0] == 409
    assert env["done"](rid) and env["sent"] == ["hi"]


def test_bad_answers_and_missing_token(env):
    rid = env["new"]()
    assert env["req"]("POST", f"/api/interrupted/{rid}", {"answer": "maybe"})[0] == 400
    assert env["req"]("POST", "/api/interrupted/nope", {"answer": "yes"})[0] == 409
    assert env["req"]("POST", f"/api/interrupted/{rid}", {"answer": "retry"}, token="x")[0] == 403
    assert env["req"]("GET", "/api/interrupted")[1] != []


def test_owners_see_and_settle_only_their_own(env):
    app, rid = env["app"], env["new"](owner="alice")
    assert [r["run_id"] for r in app.interrupted("alice")] == [rid]
    assert app.interrupted("bob") == []
    with pytest.raises(PermissionError):
        app.settle(rid, "retry", "bob")
    assert [r["run_id"] for r in app.interrupted("alice")] == [rid]


def test_yes_is_refused_while_the_write_is_running(tmp_path):
    with Store(tmp_path / "f.db") as s:
        rt = Runtime(s.db)
        rid = rt.create("t", "in")

        def post():
            with pytest.raises(CannotResume):
                rt.settle(rid, "yes")
            return "real result"

        rt.execute(rid, lambda ctx: ctx.step("tool", "p", {}, post, side_effect=True))
        assert rt.get(rid).output == "real result"


def test_browser_settles_the_seeded_interrupted_write(tmp_path):
    pw = pytest.importorskip("playwright.sync_api")
    home = demo.build(tmp_path / "home")["home"]

    app = dashboard.App(home / "foreman.db", home, lambda rid: demo.resume(home, rid))
    httpd = dashboard.serve(app, 0)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    try:
        with pw.sync_playwright() as p:
            b = p.chromium.launch()
            try:
                page = b.new_page()
                page.goto(f"http://127.0.0.1:{httpd.server_address[1]}/")
                card = page.locator("#interrupted")
                pw.expect(card).to_contain_text("gh_pr_comment")
                card.get_by_role("button", name="Send it now").click()
                pw.expect(card).to_be_hidden(timeout=15000)
            finally:
                b.close()
        with Store(home / "foreman.db") as s:
            rid = s.db.execute(
                "SELECT run_id FROM steps WHERE name='gh_pr_comment' AND kind='tool'"
            ).fetchone()[0]
            for _ in range(200):
                if Runtime(s.db).get(rid).status == DONE:
                    break
                time.sleep(0.05)
            assert "comment posted" in Runtime(s.db).get(rid).output
    finally:
        httpd.shutdown()
        httpd.server_close()
