"""Connector registry.

A connector is anything with:
    name: str
    available() -> (bool, reason)
    collect(since) -> list[Event]     # read-only, for standups and watchers
    tools() -> list[Tool]             # actions the `ask` agent may take

A failing connector never sinks the run: errors are reported per source.
"""

from __future__ import annotations

from datetime import datetime
from typing import Protocol

from ..config import Config
from ..events import Event, Tool


class Connector(Protocol):
    name: str

    def available(self) -> tuple[bool, str]: ...
    def collect(self, since: datetime) -> list[Event]: ...
    def tools(self) -> list[Tool]: ...


def build(cfg: Config) -> list[Connector]:
    from .browser import BrowserConnector
    from .git import GitConnector
    from .github import GitHubConnector
    from .jira import JiraConnector
    from .kb import KBConnector

    conns: list[Connector] = [GitConnector(cfg.repos, cfg.author)]
    if cfg.github:
        conns.append(GitHubConnector())
    conns += [JiraConnector(cfg.jira_jql), KBConnector(cfg.kb_path), BrowserConnector()]
    return conns


def gather(conns: list[Connector], since: datetime) -> tuple[list[Event], dict[str, str]]:
    events: list[Event] = []
    errors: dict[str, str] = {}
    for c in conns:
        ok, why = c.available()
        if not ok:
            continue
        try:
            events.extend(c.collect(since))
        except Exception as exc:  # noqa: BLE001 - isolate each source on purpose
            errors[c.name] = f"{type(exc).__name__}: {exc}"
    events.sort(key=lambda e: e.when)
    return events, errors


def all_tools(conns: list[Connector]) -> list[Tool]:
    out: list[Tool] = []
    for c in conns:
        if c.available()[0]:
            out.extend(c.tools())
    return out
