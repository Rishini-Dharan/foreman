"""GitHub via the authenticated `gh` CLI (Foreman never handles the token).

Events: your PRs, reviews you gave, review requests waiting on you, failing CI on your PRs.
"""

from __future__ import annotations

import json
import re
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

    def ci_failures(self, url: str) -> str:
        """Failing checks on a PR -> the failed-step logs of their Actions runs (tail)."""
        checks = json.loads(self._gh("pr", "checks", url, "--json", "name,state,link") or "[]")
        failed = [c for c in checks if c.get("state", "").upper() in ("FAILURE", "ERROR")]
        if not failed:
            return "no failing checks"
        m = re.match(r"https://github\.com/([^/]+/[^/]+)/pull/\d+", url)
        repo = m.group(1) if m else ""
        out, seen = [], set()
        for c in failed[:3]:
            rm = re.search(r"/actions/runs/(\d+)", c.get("link", ""))
            if not rm or rm.group(1) in seen:
                out.append(f"## {c['name']}: failed (no Actions log link: {c.get('link', '')})")
                continue
            seen.add(rm.group(1))
            log = self._gh("run", "view", rm.group(1), "--repo", repo, "--log-failed")
            out.append(f"## {c['name']} (run {rm.group(1)})\n{log[-6000:]}")
        return "\n\n".join(out)

    def tools(self) -> list[Tool]:
        url = {"url": {"type": "string", "description": "full PR URL"}}
        return [
            Tool("gh_ci_failures", "Failed CI checks on a PR with the tail of their failed-step logs.",
                 {"type": "object", "properties": url, "required": ["url"]}, self.ci_failures),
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
