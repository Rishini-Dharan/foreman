"""Jira Cloud via REST (env: JIRA_BASE_URL, JIRA_EMAIL, JIRA_API_TOKEN)."""

from __future__ import annotations

import base64
import json
import math
import os
import re
import urllib.parse
from collections.abc import Callable, Mapping
from datetime import datetime

from ..config import env_number
from ..events import Event, Tool
from ..fetch import send

JIRA_TIMEOUT = env_number("FOREMAN_JIRA_TIMEOUT", "30")

MAX_FOUND = 100  # issues a standup looks at
MAX_LISTED = 30  # issues one jira_search shows


def _http(method: str, url: str, auth: str, body: dict | None = None) -> dict:
    raw = send(
        url,
        method=method,
        data=json.dumps(body).encode() if body else None,
        headers={
            "Authorization": f"Basic {auth}",
            "Accept": "application/json",
            "Content-Type": "application/json",
        },
        timeout=JIRA_TIMEOUT,
    )
    return json.loads(raw) if raw else {}


class JiraConnector:
    name = "jira"

    def __init__(
        self, jql: str, http: Callable[..., dict] = _http, env: Mapping[str, str] = os.environ
    ) -> None:
        self.jql, self.http = jql, http
        self.base = env.get("JIRA_BASE_URL", "").rstrip("/")
        email, token = env.get("JIRA_EMAIL", ""), env.get("JIRA_API_TOKEN", "")
        self.auth = (
            base64.b64encode(f"{email}:{token}".encode()).decode() if email and token else ""
        )

    def available(self) -> tuple[bool, str]:
        return (bool(self.base and self.auth), "set JIRA_BASE_URL, JIRA_EMAIL, JIRA_API_TOKEN")

    def _search_text(self, jql: str) -> str:
        found = self._search(jql, MAX_LISTED)
        lines = [
            f"{i['key']}: {i['fields']['summary']} [{i['fields']['status']['name']}]" for i in found
        ]
        if len(found) >= MAX_LISTED:
            lines.append(f"[only the first {MAX_LISTED} are shown; narrow the search for others]")
        return "\n".join(lines) or "(no issues)"

    def _search(self, jql: str, limit: int) -> list[dict]:
        q = urllib.parse.urlencode(
            {"jql": jql, "maxResults": limit, "fields": "summary,status,updated"}
        )
        return self.http("GET", f"{self.base}/rest/api/3/search/jql?{q}", self.auth).get(
            "issues", []
        )

    def collect(self, since: datetime) -> list[Event]:
        # `updated >= -1d` would miss Friday's tickets on Monday, so look back as far as asked.
        days = max(1, math.ceil((datetime.now(since.tzinfo) - since).total_seconds() / 86400))
        jql = re.sub(r"(\bupdated\s*>=?\s*)-\d+d\b", rf"\g<1>-{days}d", self.jql, flags=re.I)
        out = []
        found = self._search(jql, MAX_FOUND)
        for it in found:
            f = it["fields"]
            when = datetime.strptime(f["updated"], "%Y-%m-%dT%H:%M:%S.%f%z")
            if when >= since:
                out.append(
                    Event(
                        "jira",
                        "issue",
                        f"{it['key']} {f['summary']} ({f['status']['name']})",
                        when,
                        project=it["key"].split("-")[0],
                        url=f"{self.base}/browse/{it['key']}",
                    )
                )
        if len(found) >= MAX_FOUND:
            from . import PartlyCollected

            raise PartlyCollected(f"only the first {MAX_FOUND} issues are included", out)
        return out

    def _comment(self, key: str, body: str) -> str:
        if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*-\d+", key):  # it becomes part of the URL
            raise ValueError(f"not a Jira issue key: {key!r}; expected one like ABC-123")
        doc = {
            "type": "doc",
            "version": 1,
            "content": [{"type": "paragraph", "content": [{"type": "text", "text": body}]}],
        }
        self.http("POST", f"{self.base}/rest/api/3/issue/{key}/comment", self.auth, {"body": doc})
        return f"commented on {key}"

    def _create(
        self, project: str, summary: str, description: str = "", issuetype: str = "Task"
    ) -> str:
        doc = {
            "type": "doc",
            "version": 1,
            "content": [
                {"type": "paragraph", "content": [{"type": "text", "text": line or " "}]}
                for line in (description or " ").splitlines()
            ],
        }
        r = self.http(
            "POST",
            f"{self.base}/rest/api/3/issue",
            self.auth,
            {
                "fields": {
                    "project": {"key": project},
                    "summary": summary[:250],
                    "issuetype": {"name": issuetype},
                    "description": doc,
                }
            },
        )
        return f"created {r.get('key')} {self.base}/browse/{r.get('key')}"

    def tools(self) -> list[Tool]:
        return [
            Tool(
                "jira_create_issue",
                "Create a Jira issue. Visible to others.",
                {
                    "type": "object",
                    "properties": {
                        "project": {"type": "string", "description": "project key, e.g. CPD"},
                        "summary": {"type": "string"},
                        "description": {"type": "string"},
                        "issuetype": {"type": "string", "description": "Task, Bug, Story"},
                    },
                    "required": ["project", "summary"],
                },
                self._create,
                writes=True,
            ),
            Tool(
                "jira_search",
                "Search Jira issues with JQL.",
                {"type": "object", "properties": {"jql": {"type": "string"}}, "required": ["jql"]},
                self._search_text,
            ),
            Tool(
                "jira_comment",
                "Add a comment to a Jira issue. Visible to others.",
                {
                    "type": "object",
                    "properties": {"key": {"type": "string"}, "body": {"type": "string"}},
                    "required": ["key", "body"],
                },
                self._comment,
                writes=True,
            ),
        ]
