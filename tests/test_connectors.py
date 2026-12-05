import json
import urllib.parse
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from foreman.connectors import all_tools
from foreman.connectors.git import GitConnector
from foreman.connectors.github import GitHubConnector
from foreman.connectors.jira import JiraConnector

NOW = datetime(2026, 12, 7, 10, 0, tzinfo=timezone.utc)


def pr(title, url, updated="2026-12-07T08:00:00Z", created="2026-12-06T08:00:00Z", state="OPEN"):
    return {"title": title, "url": url, "state": state, "updatedAt": updated,
            "createdAt": created, "repository": {"nameWithOwner": "org/app"}, "number": 1}


class FakeGh:
    """Routes `gh search prs <query...>` to canned results by query flag."""

    def __init__(self, routes, fail=False):
        self.routes, self.fail, self.calls = routes, fail, []

    def __call__(self, args, **kw):
        self.calls.append(args)
        if self.fail:
            return SimpleNamespace(returncode=1, stdout="", stderr="HTTP 401: bad creds")
        for flag, result in self.routes.items():
            if flag in args:
                return SimpleNamespace(returncode=0, stdout=json.dumps(result), stderr="")
        return SimpleNamespace(returncode=0, stdout="[]", stderr="")


# --- github ------------------------------------------------------------------------

def test_github_collect_classifies_events():
    gh = FakeGh({
        "--checks=failure": [pr("Red build", "u/ci")],
        "--review-requested=@me": [pr("Please review", "u/rr", created="2026-12-01T00:00:00Z")],
        "--reviewed-by=@me": [pr("I reviewed", "u/rv"), pr("Mine too", "u/mine")],
        "--author=@me": [pr("My PR", "u/mine", state="MERGED"),
                         pr("Old PR", "u/old", updated="2026-11-01T00:00:00Z")],
    })
    evs = GitHubConnector(run=gh, which=lambda _: "gh").collect(NOW - timedelta(days=1))
    kinds = {(e.kind, e.url) for e in evs}
    assert ("pr_merged", "u/mine") in kinds
    assert ("review", "u/rv") in kinds
    assert ("review", "u/mine") not in kinds          # deduped against own PR
    assert ("review_requested", "u/rr") in kinds      # old request still reported
    assert not any(e.url == "u/old" for e in evs)     # outside the window


def test_github_gh_failure_raises_with_stderr():
    c = GitHubConnector(run=FakeGh({}, fail=True), which=lambda _: "gh")
    with pytest.raises(RuntimeError, match="401"):
        c.collect(NOW)


def test_github_unavailable_without_cli():
    assert GitHubConnector(which=lambda _: None).available() == (False, "gh CLI not installed")


def test_github_comment_tool_is_marked_write():
    tools = {t.name: t for t in GitHubConnector(which=lambda _: "gh").tools()}
    assert tools["gh_pr_comment"].writes and not tools["gh_pr_diff"].writes


# --- git ---------------------------------------------------------------------------

def test_git_failure_and_unknown_repo():
    bad = lambda args, **kw: SimpleNamespace(returncode=128, stdout="", stderr="not a git repo")
    c = GitConnector(["C:/x/app"], run=bad)
    with pytest.raises(RuntimeError, match="not a git repo"):
        c.collect(NOW)
    log = {t.name: t for t in c.tools()}["git_log"]
    with pytest.raises(ValueError, match="unknown repo"):
        log.fn(repo="nope")


def test_git_unavailable_without_repos():
    assert GitConnector([]).available()[0] is False


def test_git_real_repo(tmp_path):
    """Integration: a real throwaway repo through the real `git` binary."""
    import subprocess
    run = lambda *a: subprocess.run(["git", "-C", str(tmp_path), *a], check=True,
                                    capture_output=True)
    run("init", "-q")
    run("config", "user.email", "t@t")
    run("config", "user.name", "Tester")
    (tmp_path / "f.txt").write_text("x")
    run("add", ".")
    run("commit", "-qm", "first commit")
    c = GitConnector([str(tmp_path)], author="Tester")
    evs = c.collect(datetime.now().astimezone() - timedelta(hours=1))
    assert [e.title for e in evs] == ["first commit"]
    status = {t.name: t for t in c.tools()}["git_status"].fn(repo=tmp_path.name)
    assert "##" in status


# --- jira --------------------------------------------------------------------------

ENV = {"JIRA_BASE_URL": "https://x.atlassian.net/", "JIRA_EMAIL": "a@b", "JIRA_API_TOKEN": "t"}


def issue(key, updated="2026-12-07T09:00:00.000+0000", status="In Progress"):
    return {"key": key, "fields": {"summary": f"Do {key}", "updated": updated,
                                   "status": {"name": status}}}


def test_jira_unavailable_without_env():
    assert JiraConnector("jql", env={}).available()[0] is False


def test_jira_collect_filters_by_time_and_builds_urls():
    seen = []

    def http(method, url, auth, body=None):
        seen.append((method, url))
        return {"issues": [issue("CPD-1"), issue("CPD-2", updated="2026-11-01T00:00:00.000+0000")]}

    evs = JiraConnector("assignee = currentUser()", http=http, env=ENV).collect(NOW - timedelta(days=1))
    assert [e.title for e in evs] == ["CPD-1 Do CPD-1 (In Progress)"]
    assert evs[0].url == "https://x.atlassian.net/browse/CPD-1" and evs[0].project == "CPD"
    q = urllib.parse.parse_qs(urllib.parse.urlparse(seen[0][1]).query)
    assert q["jql"] == ["assignee = currentUser()"]


def test_jira_comment_sends_adf_body():
    sent = {}

    def http(method, url, auth, body=None):
        sent.update(method=method, url=url, body=body)
        return {}

    c = JiraConnector("j", http=http, env=ENV)
    tools = {t.name: t for t in c.tools()}
    assert tools["jira_comment"].writes
    assert tools["jira_comment"].fn(key="CPD-1", body="done") == "commented on CPD-1"
    assert sent["method"] == "POST" and sent["url"].endswith("/issue/CPD-1/comment")
    assert sent["body"]["body"]["content"][0]["content"][0]["text"] == "done"


def test_all_tools_skips_unavailable_connectors():
    names = {t.name for t in all_tools([GitConnector([]), JiraConnector("j", env=ENV)])}
    assert "git_log" not in names and "jira_search" in names
