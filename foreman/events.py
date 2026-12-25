"""Shared data shapes: Event (something that happened) and Tool (something an agent can do)."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime


@dataclass(frozen=True)
class Event:
    source: str  # connector name: git | github | jira | kb ...
    kind: str  # commit | pr_open | pr_merged | review | review_requested | ci_failed | issue
    title: str
    when: datetime
    project: str = ""
    url: str = ""
    meta: dict = field(default_factory=dict, compare=False, hash=False)

    def line(self) -> str:
        where = f"[{self.project}] " if self.project else ""
        return f"- {self.source}/{self.kind}: {where}{self.title}"


@dataclass(frozen=True)
class Tool:
    """A function the agent may call. `writes=True` means it changes the outside world
    and must pass the human approval gate before running."""

    name: str
    description: str
    parameters: dict  # JSON Schema for arguments
    fn: Callable[..., str]
    writes: bool = False
    # Name of the argument holding a URL this tool opens. The URL can carry data out, so the
    # policy asks before opening a host that is not in `browse_domains`.
    egress: str | None = None

    def schema(self) -> dict:
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": self.parameters,
            },
        }
