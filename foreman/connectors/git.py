"""Local git repos: your commits, plus read-only tools for the agent."""

from __future__ import annotations

import subprocess
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any

from ..events import Event, Tool
from ..shaping import clip, shape_diff, whole_number

SEP = "\x1f"
MAX_LOG = 200  # commits one git_log call returns


class GitConnector:
    name = "git"

    def __init__(
        self, repos: list[str], author: str = "", run: Callable[..., Any] = subprocess.run
    ) -> None:
        self.repos, self.author, self.run = repos, author, run

    def available(self) -> tuple[bool, str]:
        return (bool(self.repos), "" if self.repos else "no repos in config")

    def _git(self, repo: str, *args: str) -> str:
        res = self.run(
            ["git", "-C", repo, *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",  # a diff shows files in whatever encoding they have
            timeout=30,
        )
        if res.returncode != 0:
            raise RuntimeError(f"git {args[0]} failed in {repo}: {res.stderr.strip()[:200]}")
        if res.stdout is None:
            raise RuntimeError(f"git {args[0]} in {repo}: no output could be read")
        return str(res.stdout)

    def collect(self, since: datetime) -> list[Event]:
        out: list[Event] = []
        failed: list[str] = []
        for repo in self.repos:
            try:
                out += self._commits(repo, since)
            except (RuntimeError, OSError, subprocess.SubprocessError) as exc:
                failed.append(str(exc))  # one missing folder must not hide the other repos
        if failed:
            from . import PartlyCollected

            raise PartlyCollected("; ".join(failed), out)
        return out

    def _commits(self, repo: str, since: datetime) -> list[Event]:
        out = []
        args = [
            "log",
            "--exclude=refs/stash",  # `git stash` makes commits too
            "--all",
            "--no-merges",
            f"--since={since.isoformat()}",
            f"--format=%H{SEP}%aI{SEP}%s",
        ]
        if self.author:
            args.append(f"--author={self.author}")
        for row in self._git(repo, *args).splitlines():
            sha, when, subject = row.split(SEP, 2)
            out.append(
                Event(
                    "git",
                    "commit",
                    subject,
                    datetime.fromisoformat(when),
                    project=Path(repo).name,
                    meta={"sha": sha[:8]},
                )
            )
        return out

    def _repo(self, name: str) -> str:
        for r in self.repos:
            if Path(r).name == name or r == name:
                return r
        raise ValueError(f"unknown repo {name!r}; known: {[Path(r).name for r in self.repos]}")

    def tools(self) -> list[Tool]:
        repo_arg = {"repo": {"type": "string", "description": "repo folder name"}}
        return [
            Tool(
                "git_status",
                "Branch and uncommitted changes of a repo.",
                {"type": "object", "properties": repo_arg, "required": ["repo"]},
                lambda repo: clip(self._git(self._repo(repo), "status", "-sb"), 4000),
            ),
            Tool(
                "git_diff",
                "Uncommitted diff of a repo: exact file list first, then hunks within a budget.",
                {"type": "object", "properties": repo_arg, "required": ["repo"]},
                lambda repo: shape_diff(self._git(self._repo(repo), "diff", "HEAD")) or "(clean)",
            ),
            Tool(
                "git_log",
                "Recent commits of a repo.",
                {
                    "type": "object",
                    "properties": {**repo_arg, "n": {"type": "integer", "maximum": MAX_LOG}},
                    "required": ["repo"],
                },
                lambda repo, n=15: self._git(
                    self._repo(repo),
                    "log",
                    f"-{whole_number(n, 'n', 1, MAX_LOG)}",
                    "--format=%h %ad %s",
                    "--date=short",
                ),
            ),
        ]
