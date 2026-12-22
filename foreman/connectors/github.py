"""GitHub via the authenticated `gh` CLI (Foreman never handles the token).

Events: your PRs, reviews you gave, review requests waiting on you, failing CI on your PRs.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from datetime import datetime
from typing import Any, cast

from ..events import Event, Tool
from ..shaping import error_excerpt, shape_diff

FIELDS = "title,url,state,updatedAt,createdAt,repository,number"


def _ts(s: str) -> datetime:
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


_CHECK_FAILURE_STATES = frozenset(
    {"FAILURE", "ERROR", "TIMED_OUT", "CANCELLED", "ACTION_REQUIRED", "STARTUP_FAILURE"}
)
_CHECK_PASSING_STATES = frozenset({"SUCCESS", "NEUTRAL"})


def _classify_check(conclusion: str | None, state: str | None, status: str | None) -> str:
    v = (conclusion or state or status or "").upper()
    if v in _CHECK_FAILURE_STATES:
        return "failing"
    if v in _CHECK_PASSING_STATES:
        return "passing"
    if v == "SKIPPED":
        return "skipped"
    return "pending"


def _overall_status(groups: dict[str, list[str]]) -> str:
    if not any(groups.values()):
        return "none"
    if groups["failing"]:
        return "failing"
    if groups["pending"]:
        return "pending"
    return "passing"


class GitHubConnector:
    name = "github"

    def __init__(self, run=subprocess.run, which=shutil.which, shaped: bool = True):
        """shaped=False restores the old blind-truncation outputs (benchmark control)."""
        self.run, self.which, self.shaped = run, which, shaped

    def available(self) -> tuple[bool, str]:
        return (True, "") if self.which("gh") else (False, "gh CLI not installed")

    def _gh(self, *args: str) -> str:
        res = self.run(["gh", *args], capture_output=True, text=True, encoding="utf-8", timeout=60)
        if res.returncode != 0:
            raise RuntimeError(f"gh {args[0]} failed: {res.stderr.strip()[:200]}")
        return str(res.stdout)

    def _search(self, *query: str) -> list[dict]:
        raw = self._gh("search", "prs", *query, "--json", FIELDS, "--limit", "50") or "[]"
        return cast(list[dict[str, Any]], json.loads(raw))

    def collect(self, since: datetime) -> list[Event]:
        day = since.date().isoformat()
        out, seen = [], set()

        def add(kind: str, pr: dict, when: datetime, **meta):
            out.append(
                Event(
                    "github",
                    kind,
                    pr["title"],
                    when,
                    project=pr["repository"]["nameWithOwner"],
                    url=pr["url"],
                    meta=meta,
                )
            )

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
        failed = [c for c in checks if (c.get("state") or "").upper() in _CHECK_FAILURE_STATES]
        if not failed:
            return "no failing checks"
        m = re.match(r"https://github\.com/([^/]+/[^/]+)/pull/\d+", url)
        repo = m.group(1) if m else ""
        out, seen = [], set()
        for c in failed[:3]:
            rm = re.search(r"/actions/runs/(\d+)", c.get("link", ""))
            if not rm:
                out.append(f"## {c['name']}: failed (no Actions log link: {c.get('link', '')})")
                continue
            if rm.group(1) in seen:
                out.append(f"## {c['name']} (run {rm.group(1)}: logs included above)")
                continue
            seen.add(rm.group(1))
            log = self._gh("run", "view", rm.group(1), "--repo", repo, "--log-failed")
            body = error_excerpt(log) if self.shaped else log[-6000:]
            out.append(f"## {c['name']} (run {rm.group(1)})\n{body}")
        return "\n\n".join(out)

    def pr_diff(self, url: str) -> str:
        d = self._gh("pr", "diff", url)
        return shape_diff(d) if self.shaped else d[:15000]

    def pr_status(self, url: str) -> str:
        """Everything usually needed to judge a PR, in one call: state, mergeability,
        review decision, every check with its result, exact file list with +/- counts,
        and (only if something failed) the first error of each failing check."""
        d = json.loads(
            self._gh(
                "pr",
                "view",
                url,
                "--json",
                "title,state,isDraft,mergeable,reviewDecision,statusCheckRollup,"
                "changedFiles,additions,deletions,files,baseRefName,headRefName",
            )
        )
        groups: dict[str, list[str]] = {"passing": [], "failing": [], "pending": [], "skipped": []}
        for c in d.get("statusCheckRollup") or []:
            name = c.get("name") or c.get("context") or "?"
            groups[_classify_check(c.get("conclusion"), c.get("state"), c.get("status"))].append(
                name
            )
        overall = _overall_status(groups)
        lines = [
            f"{d['title']}",
            f"state: {d['state']}{' (draft)' if d.get('isDraft') else ''} | mergeable: "
            f"{d.get('mergeable')} | review: {d.get('reviewDecision') or 'none'} | "
            f"{d.get('headRefName')} -> {d.get('baseRefName')}",
            f"checks: {overall} ({len(groups['passing'])} passing, {len(groups['failing'])} "
            f"failing, {len(groups['pending'])} pending, {len(groups['skipped'])} skipped)",
        ]
        if groups["failing"]:
            lines.append("  failing: " + ", ".join(groups["failing"]))
        lines.append(
            f"files changed: {d.get('changedFiles')} (+{d.get('additions')} -{d.get('deletions')})"
        )
        lines += [
            f"  {f['path']}  +{f.get('additions', 0)} -{f.get('deletions', 0)}"
            for f in (d.get("files") or [])[:100]
        ]
        if groups["failing"]:
            try:
                lines.append("\nfailure details:\n" + self.ci_failures(url))
            except RuntimeError as exc:
                lines.append(f"\n(could not fetch failure logs: {exc})")
        return "\n".join(lines)

    def tools(self) -> list[Tool]:
        url = {"url": {"type": "string", "description": "full PR URL"}}
        status = (
            []
            if not self.shaped
            else [
                Tool(
                    "gh_pr_status",
                    "One call for a PR's full status: state, mergeable, review "
                    "decision, every check's result, exact list of changed files "
                    "with +/- counts, and the first error of any failing check. "
                    "Use this first when assessing a PR.",
                    {"type": "object", "properties": url, "required": ["url"]},
                    self.pr_status,
                )
            ]
        )
        return status + [
            Tool(
                "gh_ci_failures",
                "Failed CI checks on a PR with the tail of their failed-step logs.",
                {"type": "object", "properties": url, "required": ["url"]},
                self.ci_failures,
            ),
            Tool(
                "gh_pr_view",
                "Title, body, checks and review state of a PR.",
                {"type": "object", "properties": url, "required": ["url"]},
                lambda url: self._gh(
                    "pr", "view", url, "--json", "title,body,state,reviewDecision,statusCheckRollup"
                )[:8000],
            ),
            Tool(
                "gh_pr_diff",
                "Diff of a PR: exact file list with +/- counts first, then hunks "
                "within a size budget."
                if self.shaped
                else "Diff of a PR (truncated).",
                {"type": "object", "properties": url, "required": ["url"]},
                self.pr_diff,
            ),
            Tool(
                "gh_pr_comment",
                "Post a comment on a PR. Visible to others.",
                {
                    "type": "object",
                    "properties": {**url, "body": {"type": "string"}},
                    "required": ["url", "body"],
                },
                lambda url, body: self._gh("pr", "comment", url, "--body", body) or "posted",
                writes=True,
            ),
        ]
