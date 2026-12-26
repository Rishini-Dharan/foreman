"""Errors the user can fix. The CLI prints them as one line and exits 1; any other
exception is a bug and keeps its traceback.

Each class also derives from the builtin it replaces, so `except KeyError` still works.
"""

from __future__ import annotations

import http.client
import json
import sqlite3
import subprocess
import tomllib
import urllib.error


class UserError(Exception):
    def __init__(self, message: str) -> None:
        Exception.__init__(self, message)  # the builtin bases may want other arguments

    def __str__(self) -> str:  # KeyError would print its message in quotes
        return Exception.__str__(self)


class NotFound(UserError, KeyError):
    """No run or approval with this id."""


class AlreadyDecided(UserError, ValueError):
    """The approval was approved or denied before."""


class CannotResume(UserError, RuntimeError, LookupError):
    """The run exists but this process cannot continue it."""


class BadFile(UserError, tomllib.TOMLDecodeError):
    """config.toml or policy.toml is not usable."""


class DatabaseUnavailable(UserError, sqlite3.OperationalError):
    """The configured Postgres server does not accept the connection."""


class PortInUse(UserError, OSError):
    """Another program listens on the port."""


class CommandNotFound(UserError, OSError):
    """The program to start does not exist or cannot be started."""


class ContextTooLong(UserError):
    """The conversation does not fit FOREMAN_MAX_CONTEXT_CHARS."""


class OutcomeUnknown(Exception):
    """The request went out but its answer never arrived, so it may have taken effect."""


class DownstreamLost(OutcomeUnknown, RuntimeError):
    """A wrapped MCP server stopped answering in the middle of a request."""


def outcome_unknown(exc: BaseException) -> bool:
    """Could the write that raised this have happened anyway?

    A timeout or a dropped connection says nothing about the other side. A refusal (HTTP 4xx,
    a failed `gh` command, a connection that was never made) means nothing was sent."""
    if isinstance(exc, urllib.error.HTTPError):
        return exc.code >= 500
    if isinstance(exc, urllib.error.URLError):
        return isinstance(exc.reason, BaseException) and outcome_unknown(exc.reason)
    if isinstance(exc, ConnectionRefusedError):
        return False
    return isinstance(
        exc,
        (
            OutcomeUnknown,
            TimeoutError,
            ConnectionError,
            subprocess.TimeoutExpired,
            http.client.HTTPException,
            json.JSONDecodeError,  # the reply to a request that was accepted
        ),
    )
