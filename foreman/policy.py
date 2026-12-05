"""Per-tool policy: allow | ask | deny.

$FOREMAN_HOME/policy.toml:

    default_read  = "allow"
    default_write = "ask"
    [tools]
    kb_save       = "allow"     # I trust it to write notes
    gh_pr_comment = "ask"
    jira_comment  = "deny"      # never from an agent

Patterns: exact name, or prefix ending in "*" ("gh_*"). Exact beats prefix; longer prefix wins.
"""

from __future__ import annotations

import tomllib
from dataclasses import dataclass, field
from pathlib import Path

from .events import Tool

ALLOW, ASK, DENY = "allow", "ask", "deny"
_VALID = {ALLOW, ASK, DENY}


@dataclass
class Policy:
    default_read: str = ALLOW
    default_write: str = ASK
    tools: dict[str, str] = field(default_factory=dict)

    def __post_init__(self):
        for k, v in [("default_read", self.default_read), ("default_write", self.default_write),
                     *self.tools.items()]:
            if v not in _VALID:
                raise ValueError(f"policy {k!r}: {v!r} is not one of {sorted(_VALID)}")

    def decide(self, tool: Tool) -> str:
        if tool.name in self.tools:
            return self.tools[tool.name]
        prefixes = sorted((p for p in self.tools if p.endswith("*")
                           and tool.name.startswith(p[:-1])), key=len, reverse=True)
        if prefixes:
            return self.tools[prefixes[0]]
        return self.default_write if tool.writes else self.default_read


def load(path: Path) -> Policy:
    if not path.exists():
        return Policy()
    data = tomllib.loads(path.read_text(encoding="utf-8"))
    return Policy(data.get("default_read", ALLOW), data.get("default_write", ASK),
                  dict(data.get("tools", {})))
