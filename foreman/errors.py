"""Errors the user can fix. The CLI prints them as one line and exits 1; any other
exception is a bug and keeps its traceback.

Each class also derives from the builtin it replaces, so `except KeyError` still works.
"""

from __future__ import annotations

import sqlite3
import tomllib


class UserError(Exception):
    def __init__(self, message: str):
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
