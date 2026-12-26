"""GitHub via the authenticated `gh` CLI (Foreman never handles the token).

Events: your PRs, reviews you gave, review requests waiting on you, failing CI on your PRs.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from collections.abc import Callable
from datetime import datetime
from typing import Any, cast

from ..errors import OutcomeUnknown
from ..events import Event, Tool
from ..shaping import clip, error_excerpt, shape_diff

MAX_FOUND = 50  # pull requests one search returns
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


_REQUESTS = """query { viewer { login }
  search(query: "is:pr is:open review-requested:@me", type: ISSUE, first: 50) { nodes {
    ... on PullRequest { url timelineItems(itemTypes: REVIEW_REQUESTED_EVENT, last: 30) { nodes {
      ... on ReviewRequestedEvent { createdAt requestedReviewer { ... on User { login } } }
  } } } } } }"""


# `gh` reports a lost reply as a failed command. These say the request may have arrived ...
_LOST = re.compile(
    r"timeout|timed out|deadline exceeded|\bEOF\b|unexpected end of JSON|connection reset|"
    r"forcibly closed|broken pipe|HTTP 5\d\d|stream error|connection lost",
    re.I,
)
# ... and these that there was no connection to send it on.
_NOT_SENT = re.compile(r"dial tcp|error connecting to|TLS handshake|no such host", re.I)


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

    def __init__(
        self,
        run: Callable[..., Any] = subprocess.run,
        which: Callable[[str], str | None] = shutil.which,
        shaped: bool = True,
        hosts: list[str] | None = None,
    ) -> None:
        """shaped=False restores the old blind-truncation outputs (benchmark control).
        `hosts` are GitHub Enterprise servers the tools may use besides github.com."""
        self.run, self.which, self.shaped = run, which, shaped
        self.hosts = {"github.com", *(h.lower() for h in hosts or [])}

    def _pr_url(self, url: str) -> str:
        """`gh` connects to whatever host a URL names, and the path can carry private text
        there. Only a plain pull request URL on a known host reaches it."""
        m = re.fullmatch(r"https://([\w.-]+)/([\w.-]+)/([\w.-]+)/pull/(\d+)(?:[/?#].*)?", str(url))
        if not m or m[1].lower() not in self.hosts:
            raise ValueError(
                f"not a pull request URL on {' or '.join(sorted(self.hosts))} "
                f"(set github_hosts in config.toml for GitHub Enterprise)"
            )
        return f"https://{m[1].lower()}/{m[2]}/{m[3]}/pull/{m[4]}"

    def _on_pr(self, fn: Callable[..., str]) -> Callable[..., str]:
        return lambda url, **kw: fn(self._pr_url(url), **kw)

    def _requested_at(self) -> dict[str, str]:
        """PR url -> when your review was asked for. The search only knows when it was opened."""
        try:
            reply = json.loads(self._gh("api", "graphql", "-f", f"query={_REQUESTS}"))["data"]
            me, out = reply["viewer"]["login"], {}
            for pr in reply["search"]["nodes"]:
                asked = [
                    (((e.get("requestedReviewer") or {}).get("login") == me), e["createdAt"])
                    for e in pr["timelineItems"]["nodes"]
                ]
                if asked:  # a request to you, else the newest one (to one of your teams)
                    out[pr["url"]] = max(asked)[1]
            return out
        except Exception:  # noqa: BLE001 - an estimate is better than no alert
            return {}

    def _view(self, url: str) -> str:
        d = json.loads(
            self._gh(
                "pr", "view", url, "--json", "title,body,state,reviewDecision,statusCheckRollup"
            )
        )
        d["body"] = clip(d.get("body") or "", 5000)  # inside the JSON, so it stays valid
        d["statusCheckRollup"] = [
            f"{c.get('name') or c.get('context')}: "
            f"{c.get('conclusion') or c.get('state') or c.get('status')}"
            for c in (d.get("statusCheckRollup") or [])[:100]
        ]
        return json.dumps(d)

    def available(self) -> tuple[bool, str]:
        return (True, "") if self.which("gh") else (False, "gh CLI not installed")

    def _gh(self, *args: str) -> str:
        res = self.run(
            ["gh", *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",  # a diff shows files in whatever encoding they have
            timeout=60,
        )
        if res.returncode != 0:
            raise RuntimeError(f"gh {args[0]} failed: {res.stderr.strip()[:500]}")
        if res.stdout is None:
            raise RuntimeError(f"gh {args[0]}: no output could be read")
        return str(res.stdout)

    def _comment(self, url: str, body: str) -> str:
        try:
            return self._gh("pr", "comment", url, "--body", body) or "posted"
        except RuntimeError as exc:
            if _LOST.search(str(exc)) and not _NOT_SENT.search(str(exc)):
                raise OutcomeUnknown(str(exc)) from exc
            raise

    def _search(self, *query: str) -> list[dict]:
        raw = self._gh("search", "prs", *query, "--json", FIELDS, "--limit", str(MAX_FOUND)) or "[]"
        return cast(list[dict[str, Any]], json.loads(raw))

    def collect(self, since: datetime) -> list[Event]:
        day = since.date().isoformat()
        out: list[Event] = []
        seen = set()
        add = self._adder(out)
        mine = self._search("--author=@me", f"--updated=>={day}")
        reviewed = self._search("--reviewed-by=@me", f"--updated=>={day}")

        for pr in mine:
            seen.add(pr["url"])
            when = _ts(pr["updatedAt"])
            if when >= since:
                add(f"pr_{pr['state'].lower()}", pr, when)
        for pr in reviewed:
            if pr["url"] not in seen and _ts(pr["updatedAt"]) >= since:
                add("review", pr, _ts(pr["updatedAt"]))
        waiting, failing = self._alerts(out)
        return self._complete(out, mine, reviewed, waiting, failing)

    @staticmethod
    def _complete(out: list[Event], *searches: list[dict]) -> list[Event]:
        """`out`, or PartlyCollected when a search stopped at its limit."""
        if any(len(found) >= MAX_FOUND for found in searches):
            from . import PartlyCollected

            raise PartlyCollected(f"only the first {MAX_FOUND} pull requests are included", out)
        return out

    def collect_alerts(self, since: datetime) -> list[Event]:
        """Only what `foreman watch` alerts on: half the searches of `collect`."""
        out: list[Event] = []
        waiting, failing = self._alerts(out)
        return self._complete(out, waiting, failing)

    def _alerts(self, out: list[Event]) -> tuple[list[dict], list[dict]]:
        add = self._adder(out)
        # Not time-filtered: a pending request matters however old it is.
        if waiting := self._search("--review-requested=@me", "--state=open"):
            asked = self._requested_at()
            for pr in waiting:
                at = asked.get(pr["url"])
                meta = {"requested_at": at} if at else {}
                add("review_requested", pr, _ts(at or pr["createdAt"]), **meta)
        failing = self._search("--author=@me", "--state=open", "--checks=failure")
        for pr in failing:
            add("ci_failed", pr, _ts(pr["updatedAt"]))
        return waiting, failing

    @staticmethod
    def _adder(out: list[Event]) -> Callable[..., None]:
        def add(kind: str, pr: dict, when: datetime, **meta: Any) -> None:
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

        return add

    def ci_failures(self, url: str) -> str:
        """Failing checks on a PR -> the failed-step logs of their Actions runs (tail)."""
        checks = json.loads(self._gh("pr", "checks", url, "--json", "name,state,link") or "[]")
        failed = [c for c in checks if (c.get("state") or "").upper() in _CHECK_FAILURE_STATES]
        if not failed:
            return "no failing checks"
        m = re.match(r"https://([^/]+/[^/]+/[^/]+)/pull/\d+", url)
        repo = m.group(1).removeprefix("github.com/") if m else ""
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
                    self._on_pr(self.pr_status),
                )
            ]
        )
        return status + [
            Tool(
                "gh_ci_failures",
                "Failed CI checks on a PR with the tail of their failed-step logs.",
                {"type": "object", "properties": url, "required": ["url"]},
                self._on_pr(self.ci_failures),
            ),
            Tool(
                "gh_pr_view",
                "Title, body, checks and review state of a PR.",
                {"type": "object", "properties": url, "required": ["url"]},
                self._on_pr(self._view),
            ),
            Tool(
                "gh_pr_diff",
                "Diff of a PR: exact file list with +/- counts first, then hunks "
                "within a size budget."
                if self.shaped
                else "Diff of a PR (truncated).",
                {"type": "object", "properties": url, "required": ["url"]},
                self._on_pr(self.pr_diff),
            ),
            Tool(
                "gh_pr_comment",
                "Post a comment on a PR. Visible to others.",
                {
                    "type": "object",
                    "properties": {**url, "body": {"type": "string"}},
                    "required": ["url", "body"],
                },
                self._on_pr(self._comment),
                writes=True,
            ),
        ]
