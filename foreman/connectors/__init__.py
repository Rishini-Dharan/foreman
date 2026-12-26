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
        conns.append(GitHubConnector(hosts=cfg.github_hosts))
    conns += [JiraConnector(cfg.jira_jql), KBConnector(cfg.kb_path), BrowserConnector()]
    return conns


class PartlyCollected(RuntimeError):
    """Some of a connector's sources failed; `events` holds what the others returned."""

    def __init__(self, message: str, events: list[Event]) -> None:
        super().__init__(message)
        self.events = events


def gather(
    conns: list[Connector], since: datetime, alerts_only: bool = False
) -> tuple[list[Event], dict[str, str]]:
    """`alerts_only` skips the queries whose results `foreman watch` does not use."""
    events: list[Event] = []
    errors: dict[str, str] = {}
    for c in conns:
        ok, why = c.available()
        if not ok:
            continue
        try:
            narrow = getattr(c, "collect_alerts", None) if alerts_only else None
            events.extend((narrow or c.collect)(since))
        except PartlyCollected as exc:
            events.extend(exc.events)
            errors[c.name] = str(exc)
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
