"""GitHub via the authenticated `gh` CLI (Foreman never handles the token).

Events: your PRs, reviews you gave, review requests waiting on you, failing CI on your PRs.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from datetime import datetime

from ..events import Event, Tool

FIELDS = "title,url,state,updatedAt,createdAt,repository,number"


def _ts(s: str) -> datetime:
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


class GitHubConnector:
    name = "github"

    def __init__(self, run=subprocess.run, which=shutil.which):
        self.run, self.which = run, which

    def available(self) -> tuple[bool, str]:
        return (True, "") if self.which("gh") else (False, "gh CLI not installed")

    def _gh(self, *args: str) -> str:
        res = self.run(["gh", *args], capture_output=True, text=True, encoding="utf-8", timeout=60)
        if res.returncode != 0:
            raise RuntimeError(f"gh {args[0]} failed: {res.stderr.strip()[:200]}")
        return res.stdout

    def _search(self, *query: str) -> list[dict]:
        return json.loads(self._gh("search", "prs", *query, "--json", FIELDS, "--limit", "50") or "[]")

    def collect(self, since: datetime) -> list[Event]:
        day = since.date().isoformat()
        out, seen = [], set()

        def add(kind: str, pr: dict, when: datetime, **meta):
            out.append(Event("github", kind, pr["title"], when,
                             project=pr["repository"]["nameWithOwner"], url=pr["url"], meta=meta))

        for pr in self._search("--author=@me", f"--updated=>={day}"):
            seen.add(pr["url"])
            when = _ts(pr["updatedAt"])
            if when >= since:
                add(f"pr_{pr['state'].lower()}", pr, when)
        for pr in self._search("--reviewed-by=@me", f"--updated=>={day}"):
            if pr["url"] not in seen and _ts(pr["updatedAt"]) >= since:
                add("review", pr, _ts(pr["updatedAt"]))
        # Not time-filtered: a pending request matters however old it is.
        for pr in self._search("--review-requested=@me", "--state=open"):
            add("review_requested", pr, _ts(pr["createdAt"]), waiting_since=pr["createdAt"])
        for pr in self._search("--author=@me", "--state=open", "--checks=failure"):
            add("ci_failed", pr, _ts(pr["updatedAt"]))
        return out

    def tools(self) -> list[Tool]:
        url = {"url": {"type": "string", "description": "full PR URL"}}
        return [
            Tool("gh_pr_view", "Title, body, checks and review state of a PR.",
                 {"type": "object", "properties": url, "required": ["url"]},
                 lambda url: self._gh("pr", "view", url, "--json",
                                      "title,body,state,reviewDecision,statusCheckRollup")[:8000]),
            Tool("gh_pr_diff", "Diff of a PR (truncated).",
                 {"type": "object", "properties": url, "required": ["url"]},
                 lambda url: self._gh("pr", "diff", url)[:15000]),
            Tool("gh_pr_comment", "Post a comment on a PR. Visible to others.",
                 {"type": "object", "properties": {**url, "body": {"type": "string"}},
                  "required": ["url", "body"]},
                 lambda url, body: self._gh("pr", "comment", url, "--body", body) or "posted",
                 writes=True),
        ]
