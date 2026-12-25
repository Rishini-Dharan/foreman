"""`foreman demo --public`: every visitor gets a private copy of the sandbox."""

from __future__ import annotations

import http.client
import json
import re
import threading

import pytest

from foreman import cli, demo_public


@pytest.fixture
def site(tmp_path):
    httpd = demo_public.serve(tmp_path / "demo", port=0, max_sandboxes=3, max_streams=1)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield httpd
    httpd.shutdown()
    httpd.server_close()


class Visitor:
    def __init__(self, site, cookie=""):
        self.port, self.cookie, self.token = site.server_address[1], cookie, ""

    def req(self, method, path, body=None, host=None):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=20)
        headers = {
            "Host": host or f"127.0.0.1:{self.port}",
            "Cookie": self.cookie,
            "X-Foreman-Token": self.token,
            "Content-Type": "application/json",
        }
        c.request(method, path, json.dumps(body) if body is not None else None, headers)
        r = c.getresponse()
        data = r.read().decode()
        if r.getheader("Set-Cookie"):
            self.set_cookie = r.getheader("Set-Cookie")
            self.cookie = self.set_cookie.split(";")[0]
        c.close()
        return r.status, data

    def open(self):
        status, page = self.req("GET", "/")
        assert status == 200
        self.token = re.search(r'foreman-token" content="([^"]+)"', page).group(1)
        return page

    def pending(self):
        return [a["id"] for a in json.loads(self.req("GET", "/api/approvals")[1])]


def test_visitors_do_not_see_each_others_decisions(site):
    a, b = Visitor(site), Visitor(site)
    a.open()
    b.open()
    ids = a.pending()
    assert len(ids) == 2 and b.pending() == ids
    assert a.req("POST", f"/api/approvals/{ids[0]}", {"approve": False})[0] == 200
    assert a.pending() == ids[1:] and b.pending() == ids


def test_one_visitors_token_does_not_open_another_sandbox(site):
    a, b = Visitor(site), Visitor(site)
    a.open()
    b.open()
    b.token = a.token
    assert b.req("GET", "/api/runs")[0] == 403


def test_a_returning_visitor_keeps_the_sandbox_and_can_start_over(site):
    v = Visitor(site)
    v.open()
    first, ids = v.cookie, v.pending()
    v.req("POST", f"/api/approvals/{ids[0]}", {"approve": False})
    v.open()
    assert v.cookie == first and v.pending() == ids[1:]
    assert v.req("GET", "/?reset=1")[0] == 302
    v.open()
    assert v.cookie != first and v.pending() == ids


def test_the_api_needs_a_sandbox_and_does_not_create_one(site):
    for cookie in ("", "foreman_demo=../../etc", "foreman_demo=" + "a" * 43):
        assert Visitor(site, cookie).req("GET", "/api/runs")[0] == 403
        assert Visitor(site, cookie).req("POST", "/api/approvals/1", {"approve": True})[0] == 403
    assert Visitor(site).req("GET", "/healthz") == (200, "ok")
    assert len(site.sandboxes) == 0


def test_old_sandboxes_are_removed(site, tmp_path):
    visitors = [Visitor(site) for _ in range(4)]
    for v in visitors:
        v.open()
    assert len(site.sandboxes) == 3
    assert visitors[0].req("GET", "/api/runs")[0] == 403
    assert visitors[3].req("GET", "/api/runs")[0] == 200


def test_open_streams_are_limited(site):
    v = Visitor(site)
    v.open()
    c = http.client.HTTPConnection("127.0.0.1", site.server_address[1], timeout=10)
    c.request("GET", f"/api/stream?t={v.token}", headers={"Cookie": v.cookie})
    r = c.getresponse()
    try:
        assert r.status == 200
        assert v.req("GET", f"/api/stream?t={v.token}")[0] == 503
        assert v.req("GET", "/api/runs")[0] == 200
    finally:
        r.close()
        c.close()


def test_page_says_it_is_a_demo_and_guards_stay_on(site):
    v = Visitor(site)
    page = v.open()
    assert "sample data" in page and "/?reset=1" in page
    assert "HttpOnly" in v.set_cookie and "SameSite=Lax" in v.set_cookie
    assert v.req("GET", "/", host="evil.example")[0] == 421


def test_public_demo_refuses_the_real_home(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
    home = str(tmp_path / ".foreman")
    assert cli.main(["demo", "--public", "--home", home, "--no-serve"]) == 2
    assert "refusing" in capsys.readouterr().err
