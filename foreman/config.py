"""Config from $FOREMAN_HOME/config.toml (default ~/.foreman) plus environment variables.

    author   = "you@example.com"              # git author filter
    repos    = ["C:/code/app", "C:/code/api"]
    kb_path  = "C:/Users/me/Documents/KB"     # Obsidian vault
    github   = true
    jira_jql = "assignee = currentUser() AND updated >= -1d"
    standup_at = "09:30"                      # proactive daily standup (local time)
    review_wait_hours = 4                     # alert when a review request waits this long
    watch_interval_minutes = 15
    oidc_issuer = "https://accounts.example.com"   # enables dashboard login
    oidc_client_id = "foreman"
    oidc_redirect_uri = "https://foreman.example.com/auth/callback"

Secrets come only from env: OPENROUTER_API_KEY / GROQ_API_KEY / OPENAI_API_KEY,
JIRA_BASE_URL + JIRA_EMAIL + JIRA_API_TOKEN, FOREMAN_OIDC_CLIENT_SECRET.
GitHub auth is whatever `gh` already has.
"""

from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass, field, fields
from pathlib import Path


def home() -> Path:
    return Path(os.environ.get("FOREMAN_HOME", Path.home() / ".foreman"))


@dataclass
class Config:
    author: str = ""
    repos: list[str] = field(default_factory=list)
    kb_path: str = ""
    github: bool = True
    jira_jql: str = "assignee = currentUser() AND updated >= -1d"
    standup_at: str = "09:30"
    review_wait_hours: float = 4
    watch_interval_minutes: float = 15

    db_url: str = ""   # postgres://... (overrides db_path; $FOREMAN_DB_URL wins over both)

    # OIDC login for shared dashboards; the client secret is env-only.
    oidc_issuer: str = ""
    oidc_client_id: str = ""
    oidc_redirect_uri: str = ""
    oidc_scopes: str = "openid email profile"

    @property
    def db_path(self) -> Path:
        return home() / "foreman.db"

    @property
    def db_target(self) -> str:
        """Where the DB lives: a Postgres URL if configured, else the SQLite path."""
        return os.environ.get("FOREMAN_DB_URL") or self.db_url or str(self.db_path)


def load(path: Path | None = None) -> Config:
    path = path or home() / "config.toml"
    cfg = Config()
    if path.exists():
        data = tomllib.loads(path.read_text(encoding="utf-8"))
        for f in fields(Config):
            if f.name in data:
                setattr(cfg, f.name, data[f.name])
    return cfg
