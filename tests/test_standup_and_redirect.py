"""One piece of work is one standup line, and a request cannot shape a redirect."""

from __future__ import annotations

import http.client
import threading
from datetime import datetime

import pytest

from foreman import auth, dashboard, standup
from foreman.events import Event

NOW = datetime(2026, 12, 26, 9, 0).astimezone()


def commit(title, project="app"):
    return Event("git", "commit", title, NOW, project=project)


def pr(title, kind="pr_merged", project="me/app"):
    return Event("github", kind, title, NOW, project=project, url="u")


def yesterday(events):
    text, _ = standup.write(events, None, use_llm=False)
    return text.partition("**Today**")[0]


def test_a_merged_pr_and_its_squash_commit_are_one_line():
    out = yesterday([commit("fix: login (#62)"), pr("fix: login"), pr("docs: setup")])
    assert out.count("fix: login") == 1
    assert "- app: fix: login (#62); docs: setup" in out  # and one group for the repository


def test_a_commit_on_two_branches_is_one_line():
    assert yesterday([commit("add cache"), commit("add cache")]).count("add cache") == 1


def test_different_work_is_kept():
    events = [
        commit("fix: login"),
        commit("fix: login", project="other"),
        pr("fix: login", project="me/third"),
        pr("fix: login", kind="pr_open"),
        pr("fix: login", kind="ci_failed"),
    ]
    text, _ = standup.write(events, None, use_llm=False)
    assert text.count("fix: login") == 5
    assert "me/third" in text  # no local repository of that name


def test_the_model_gets_the_same_shortened_log():
    seen = []

    class LLM:
        def complete(self, messages, **kw):
            seen.append(messages[1]["content"])
            return {"content": "ok"}

    standup.write([commit("fix: login (#62)"), pr("fix: login")], LLM())
    assert seen[0].count("fix: login") == 1


@pytest.mark.parametrize("proto", ["javascript", "ftp", "http://evil.example/?", "https"])
def test_a_forwarded_scheme_is_only_http_or_https(tmp_path, monkeypatch, proto):
    oidc = auth.OIDC("https://id.example", "c", allowed=["*"])
    monkeypatch.setattr(
        oidc, "discovery", lambda: {"authorization_endpoint": "https://id.example/authorize"}
    )
    app = dashboard.App(tmp_path / "f.db", tmp_path, oidc=oidc)
    httpd = dashboard.serve(app, 0)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    try:
        c = http.client.HTTPConnection("127.0.0.1", httpd.server_address[1], timeout=10)
        c.request("GET", "/auth/login", headers={"X-Forwarded-Proto": proto})
        r = c.getresponse()
        location = r.getheader("Location") or ""
        assert r.status == 302 and location.startswith("https://id.example/authorize?")
        want = "https" if proto == "https" else "http"
        assert f"redirect_uri={want}%3A%2F%2F127.0.0.1" in location
    finally:
        httpd.shutdown()
        httpd.server_close()
