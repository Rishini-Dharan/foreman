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
    oidc_allowed = ["me@example.com", "@example.com"]   # who may sign in; ["*"] = everyone
    max_steps = 8                             # model turns before an agent run stops
    github_hosts = ["github.example.com"]     # GitHub Enterprise, besides github.com
    owner = "alice"                           # sign-in id that owns runs started in the CLI

Secrets come only from env: OPENROUTER_API_KEY / GROQ_API_KEY / OPENAI_API_KEY,
JIRA_BASE_URL + JIRA_EMAIL + JIRA_API_TOKEN, FOREMAN_OIDC_CLIENT_SECRET.
FOREMAN_REPOS (comma-separated) and FOREMAN_KB_PATH override `repos` and `kb_path`: a
container sees the same folders at other paths. FOREMAN_MCP_PORT overrides `mcp_port`.
GitHub auth is whatever `gh` already has.
"""

from __future__ import annotations

import logging
import os
import re
import subprocess
import tomllib
from dataclasses import dataclass, field, fields
from datetime import time
from pathlib import Path
from typing import Any

from .errors import BadFile, UserError

log = logging.getLogger(__name__)


def env_number(name: str, default: str, kind: type = float) -> Any:
    """A number from the environment; a typo is reported instead of crashing every command."""
    text = os.environ.get(name, "").strip() or default
    try:
        return kind(text)
    except ValueError as e:
        raise UserError(f"{name} must be a number, not {text!r}") from e


_RANGES: dict[str, tuple[float, float, str]] = {
    "max_steps": (0, 1_000_000, "0 or more"),
    "review_wait_hours": (0, 1_000_000, "0 or more"),
    "watch_interval_minutes": (0.01, 1_000_000, "more than 0"),
    "mcp_port": (1, 65535, "from 1 to 65535"),
}


def _checked(name: str, value: Any, default: Any) -> Any:
    """A value from config.toml if it has the type of its default. `github = "false"` would
    otherwise count as true. Raises ValueError."""
    if name == "standup_at":
        if isinstance(value, time):  # 09:30:00 without quotes is a time in TOML
            return f"{value:%H:%M}"
        if not (isinstance(value, str) and re.fullmatch(r"([01]?\d|2[0-3]):[0-5]\d", value)):
            raise ValueError(f'{name} must be a time such as "09:30", not {value!r}')
        return value
    if isinstance(default, list):
        if not (isinstance(value, list) and all(isinstance(v, str) for v in value)):
            raise ValueError(f"{name} must be a list of strings")
        return value
    kinds: dict[type, tuple[tuple[type, ...], str]] = {
        bool: ((bool,), "true or false, without quotes"),
        int: ((int,), "a whole number, without quotes"),
        float: ((int, float), "a number, without quotes"),
        str: ((str,), "text in quotes"),
    }
    allowed, what = kinds[type(default)]
    if not isinstance(value, allowed) or (isinstance(value, bool) and bool not in allowed):
        raise ValueError(f"{name} must be {what}, not {value!r}")
    if name in _RANGES:
        low, high, text = _RANGES[name]
        number: Any = value
        if not low <= number <= high:  # also refuses nan
            raise ValueError(f"{name} must be {text}, not {value!r}")
    return value


def home() -> Path:
    return Path(os.environ.get("FOREMAN_HOME", "").strip() or Path.home() / ".foreman")


@dataclass
class Config:
    author: str = ""
    repos: list[str] = field(default_factory=list)
    kb_path: str = ""
    github: bool = True
    jira_jql: str = "assignee = currentUser() AND updated >= -1d"
    standup_at: str = "09:30"
    review_wait_hours: float = 4.0
    watch_interval_minutes: float = 15.0
    max_steps: int = 0  # 0 = the default of 8
    github_hosts: list[str] = field(default_factory=list)
    owner: str = ""

    db_url: str = ""  # postgres://... (overrides db_path; $FOREMAN_DB_URL wins over both)

    # OIDC login for shared dashboards; the client secret is env-only.
    oidc_issuer: str = ""
    oidc_client_id: str = ""
    oidc_redirect_uri: str = ""
    oidc_scopes: str = "openid email profile"
    oidc_allowed: list[str] = field(default_factory=list)

    # Shared MCP server (Streamable HTTP) — runs one per machine, all sessions connect to it.
    mcp_port: int = field(default_factory=lambda: env_number("FOREMAN_MCP_PORT", "8766", int))
    mcp_token_path: str = ""  # defaults to $FOREMAN_HOME/mcp_token

    @property
    def db_path(self) -> Path:
        return home() / "foreman.db"

    @property
    def db_target(self) -> str:
        """Where the DB lives: a Postgres URL if configured, else the SQLite path."""
        return os.environ.get("FOREMAN_DB_URL") or self.db_url or str(self.db_path)

    @property
    def mcp_token_file(self) -> Path:
        """Path to the MCP bearer token file."""
        if self.mcp_token_path:
            return Path(self.mcp_token_path).expanduser()
        return home() / "mcp_token"

    def get_or_create_mcp_token(self) -> str:
        """Get existing token or generate a new one."""
        token_file = self.mcp_token_file
        if token_file.exists():
            # A blank file must not count as a token: an empty token means "no auth".
            existing = token_file.read_text(encoding="utf-8").strip()
            if existing:
                return existing
        # Generate a new token
        import secrets

        token = secrets.token_urlsafe(32)
        token_file.parent.mkdir(parents=True, exist_ok=True)
        # Readable by this user only: 0600 from the start on Unix, icacls on Windows.
        fd = os.open(token_file, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with open(fd, "w", encoding="utf-8") as f:  # noqa: PTH123 - a descriptor, not a path
            f.write(token)
        try:
            if os.name == "nt":
                # Use icacls to set ACL: remove inheritance, grant current user read/write
                import getpass

                username = getpass.getuser()
                if username:
                    protect = subprocess.run(
                        [
                            "icacls",
                            str(token_file),
                            "/inheritance:r",
                            "/grant",
                            f"{username}:(R,W)",
                        ],
                        capture_output=True,
                        check=False,
                        timeout=30,
                    )
                    if protect.returncode != 0:
                        raise OSError(f"icacls returned {protect.returncode}")
            else:
                token_file.chmod(0o600)
        except (OSError, ImportError, KeyError, subprocess.SubprocessError) as e:
            # The server still works, but its owner should know who can read the token.
            log.warning("%s may be readable by other users of this computer: %s", token_file, e)
        return token


def load(path: Path | None = None) -> Config:
    path = path or home() / "config.toml"
    cfg = Config()
    if path.exists():
        try:
            settings = tomllib.loads(path.read_text(encoding="utf-8"))
        except ValueError as e:  # bad TOML or bad UTF-8
            raise BadFile(f"{path}: {e}") from e
        for f in fields(Config):
            if f.name in settings:
                try:
                    value = _checked(f.name, settings.pop(f.name), getattr(cfg, f.name))
                except ValueError as e:
                    raise BadFile(f"{path}: {e}") from e
                setattr(cfg, f.name, value)
        if settings:
            log.warning("%s: ignored unknown settings: %s", path, ", ".join(settings))
    if repos := os.environ.get("FOREMAN_REPOS", "").strip():
        cfg.repos = [r.strip() for r in repos.split(",") if r.strip()]
    if kb := os.environ.get("FOREMAN_KB_PATH", "").strip():
        cfg.kb_path = kb
    if os.environ.get("FOREMAN_MCP_PORT", "").strip():  # like every other setting
        port = env_number("FOREMAN_MCP_PORT", "8766", int)
        try:
            cfg.mcp_port = _checked("mcp_port", port, 8766)
        except ValueError as e:
            raise UserError(f"FOREMAN_MCP_PORT: {e}") from e
    return cfg
