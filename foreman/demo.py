"""`foreman demo`: a sandboxed, keyless, realistic Foreman to click through.

Builds a throwaway FOREMAN_HOME (git repo, notes vault, DB) and fills it by running the
REAL code paths (agent runs, MCP tool calls, a multi-agent plan, approvals, memory index)
against a scripted LLM, so the demo cannot drift from the product. Never touches the
user's real config, database or notes.
"""

from __future__ import annotations

import json
import random
import subprocess
import time
from collections.abc import Callable
from contextlib import suppress
from dataclasses import replace
from pathlib import Path
from typing import Any, cast

from . import agent, service, team
from . import policy as pol
from .events import Tool
from .mcp_server import MCP_TOOL_AGENT, tool_body
from .memory import Memory
from .runtime import Runtime
from .store import Store

_DEMO_MARKER = ".foreman-demo"

NOTES = {
    "projects/billing.md": "# Billing service\n## Gotchas\n- Stripe webhooks retry for 3 days: "
    "handlers must be idempotent (store event id, skip duplicates).\n"
    "- Invoice ids moved to bigint in 2026-11; old int ids still appear in logs.\n",
    "snippets/redis-timeouts.md": "# Redis timeouts in prod\nSymptom: p95 latency spikes, "
    "`TimeoutError: Timeout reading from socket`.\nFix: raise "
    "`socket_timeout` to 5s and add retry with jittered backoff; the "
    "real cause was a missing index on sessions.user_id.\n",
    "decisions/job-queue.md": "# Decision: Postgres as the job queue\n"
    "We chose a Postgres-backed queue (SELECT ... FOR UPDATE SKIP LOCKED) "
    "over Redis+Celery: one less service, transactional enqueue, "
    "fine below ~500 jobs/s. Revisit if we need fan-out.\n",
}
COMMITS = [
    "Add idempotency keys to POST /orders",
    "Retry Stripe webhooks with jittered backoff",
    "Test webhook replay is a no-op",
    "Index sessions.user_id (fixes redis-timeout spikes)",
    "Docs: job queue decision record",
]


class ScriptedLLM:
    """Plays the part of the model for seeding: planner, specialists, answers."""

    def __init__(self, script: dict[str, list[dict]]) -> None:
        self.script = {k: list(v) for k, v in script.items()}

    def complete(
        self,
        messages: list[dict],
        tools: list[dict] | None = None,
        use_cache: bool = True,
        temperature: float = 0.2,
        run_id: str | None = None,
    ) -> dict:
        system = messages[0]["content"]
        key = (
            "plan"
            if system.startswith("You plan work")
            else "summary"
            if system.startswith("Combine")
            else next((n for n, s in team.SPECIALISTS.items() if s.role in system), "ask")
        )
        return self.script[key].pop(0)


class DemoLLM:
    """Keyless model for interactions after seeding (approve -> resume in the dashboard).
    Replayed steps never reach it; it only writes the closing message after a tool runs."""

    def available(self) -> list[bool]:
        return [True]

    def complete(
        self,
        messages: list[dict],
        tools: list[dict] | None = None,
        use_cache: bool = True,
        temperature: float = 0.2,
        run_id: str | None = None,
    ) -> dict:
        system = messages[0]["content"]
        if system.startswith("Combine"):
            return {"content": "Demo summary:\n" + messages[-1]["content"][:1500]}
        last = messages[-1]
        if last["role"] == "tool":
            body = (
                last["content"].replace("<tool_output untrusted>", "").replace("</tool_output>", "")
            )
            return {"content": f"Done (demo): {body.strip()[:400]}"}
        return {
            "content": "This is the keyless demo: set OPENROUTER_API_KEY and use your own "
            "workspace to ask real questions."
        }


def demo_tools(store: Store, vault: Path, created: list | None = None) -> list[Tool]:
    """The tool set the demo runs with, both when seeding and when resuming after approval."""
    from .connectors.kb import KBConnector

    created = created if created is not None else []
    mem = Memory(store.db)

    def _create_issue(**a: Any) -> str:
        created.append(a)
        return "created BILL-231 (demo: nothing was sent)"

    return KBConnector(str(vault)).tools() + [
        mem.tool(),
        Tool(
            "git_log",
            "Recent commits.",
            {"type": "object"},
            lambda repo="billing-api", n=5: "\n".join(COMMITS[::-1][: int(n)]),
        ),
        Tool(
            "gh_ci_failures",
            "Failed CI checks with logs.",
            {"type": "object"},
            lambda url: (
                "## test (run 812)\nFAILED tests/test_webhooks.py::"
                "test_replay_is_noop - AssertionError: charge created twice"
            ),
        ),
        Tool(
            "jira_create_issue",
            "Create a Jira issue.",
            {"type": "object"},
            _create_issue,
            writes=True,
        ),
        Tool(
            "gh_pr_comment",
            "Comment on a pull request.",
            {"type": "object"},
            lambda url, body: "comment posted (demo: nothing was sent)",
            writes=True,
        ),
    ]


def resume(home: Path, rid: str) -> str:
    """Continue a demo run after a decision, with the tools it was seeded with."""
    with Store(home / "foreman.db") as store:
        tools, llm = demo_tools(store, home / "vault"), cast(Any, DemoLLM())
        return service.resume_run(rid, tools, llm, store, pol.load(home / "policy.toml")).status


class _Killed(BaseException):
    """Ends a seeded run the way a killed process does: nothing gets to clean up."""


def _call(name: str, args: dict, i: str = "c1") -> dict:
    return {"id": i, "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}


def _rmtree(path: Path) -> None:
    """rmtree that also removes read-only files (git objects are read-only; on Windows
    plain rmtree fails on them, so a second `foreman demo` crashed)."""
    import shutil
    import stat
    import sys

    def retry(func: Callable[..., object], p: str, _exc: object) -> None:
        Path(p).chmod(stat.S_IWRITE)
        func(p)

    if sys.version_info >= (3, 12):
        shutil.rmtree(path, onexc=retry)
    else:
        shutil.rmtree(path, onerror=retry)


def _safe_demo_home(home: Path) -> None:
    """Refuse to wipe anything that isn't an empty dir or a demo we created.

    An existing non-empty directory is only overwritten if it carries the demo
    marker we write on the first build; anything else (notes, a git repo, docs)
    is left untouched and build raises instead.
    """
    if not home.exists():
        return
    if not home.is_dir():
        raise FileExistsError(f"demo home {home} is not a directory")
    marker = home / _DEMO_MARKER
    if not marker.exists():
        try:
            next(home.iterdir())
        except StopIteration:
            return  # empty dir: safe to build into
        raise FileExistsError(
            f"demo home {home} already exists and is not empty "
            f"(no {_DEMO_MARKER} marker); refusing to wipe it"
        )


def build(home: Path) -> dict:
    """Create the sandbox under `home`. Returns paths. Idempotent: rebuilds from scratch.

    An existing directory is wiped only when it carries the demo marker from a
    previous build (or is empty). Anything else is left alone.
    """
    _safe_demo_home(home)
    if home.exists():
        _rmtree(home)
    repo, vault = home / "workspace" / "billing-api", home / "vault"
    repo.mkdir(parents=True)
    (home / _DEMO_MARKER).write_text("foreman demo sandbox\n", encoding="utf-8")
    for rel, text in NOTES.items():
        (vault / rel).parent.mkdir(parents=True, exist_ok=True)
        (vault / rel).write_text(text, encoding="utf-8")

    def git(*a: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["git", "-C", str(repo), *a],
            check=True,
            capture_output=True,
            text=True,
            timeout=60,
        )

    git("init", "-q")
    git("config", "user.email", "demo@example.com")
    git("config", "user.name", "Demo Dev")
    for i, msg in enumerate(COMMITS):
        (repo / f"change_{i}.txt").write_text(msg, encoding="utf-8")
        git("add", ".")
        git("commit", "-qm", msg)

    (home / "config.toml").write_text(
        f'author = "Demo Dev"\nrepos = ["{repo.as_posix()}"]\nkb_path = "{vault.as_posix()}"\n'
        "github = false\n",
        encoding="utf-8",
    )
    (home / "policy.toml").write_text('[tools]\nkb_save = "ask"\n', encoding="utf-8")

    with Store(home / "foreman.db") as store:
        _seed(store, vault)
    _seed_evals(home)
    return {"home": home, "repo": repo, "vault": vault}


def _seed(store: Store, vault: Path) -> None:
    rt = Runtime(store.db)
    mem = Memory(store.db)
    mem.index_vault(vault)
    tools = demo_tools(store, vault)

    # 1. A finished agent run that used memory (with citation)
    llm = ScriptedLLM(
        {
            "ask": [
                {"tool_calls": [_call("memory_search", {"query": "redis timeout fix"})]},
                {
                    "content": (
                        "Raise `socket_timeout` to 5s with jittered retries, "
                        "but the real fix was the missing index on "
                        "`sessions.user_id`.\nSources: snippets/redis-timeouts.md"
                    )
                },
            ]
        }
    )
    agent.run(
        "How did we fix the redis timeouts last time?",
        tools,
        cast(Any, llm),
        store,
        approve=None,
    )

    # 2. An MCP tool call from an editor
    args = {"query": "job queue decision"}
    rid = rt.create(MCP_TOOL_AGENT, json.dumps({"tool": "memory_search", "args": args}))
    rt.execute(
        rid, tool_body(next(t for t in tools if t.name == "memory_search"), args, pol.Policy())
    )

    # 3. Multi-agent: diagnose CI, then a ticket that waits for approval (a pending item)
    llm = ScriptedLLM(
        {
            "plan": [
                {
                    "content": json.dumps(
                        {
                            "steps": [
                                {
                                    "agent": "ci_doctor",
                                    "task": "Why is CI red on https://github.com/acme/billing-api/pull/57?",
                                },
                                {
                                    "agent": "ticket_writer",
                                    "task": "Open a BILL ticket for the fix.",
                                },
                            ]
                        }
                    )
                }
            ],
            "ci_doctor": [
                {
                    "tool_calls": [
                        _call(
                            "gh_ci_failures", {"url": "https://github.com/acme/billing-api/pull/57"}
                        )
                    ]
                },
                {
                    "content": "First real error: test_replay_is_noop creates the charge twice. "
                    "The webhook handler doesn't check the stored event id before charging. "
                    "Fix: check-and-insert the event id in the same transaction."
                },
            ],
            "ticket_writer": [
                {
                    "tool_calls": [
                        _call(
                            "jira_create_issue",
                            {
                                "project": "BILL",
                                "summary": "Make Stripe webhook handler idempotent",
                                "description": (
                                    "CI: test_replay_is_noop charges twice.\n"
                                    "- [ ] store event id before charging\n"
                                    "- [ ] same transaction\n"
                                    "- [ ] replay test passes"
                                ),
                            },
                        )
                    ]
                }
            ],
        }
    )
    team.run(
        "CI is red on PR 57: find out why and open a ticket for the fix.",
        tools,
        cast(Any, llm),
        rt,
        pol.Policy(),
    )

    # 4. A note-save waiting for approval (policy: kb_save = ask)
    llm = ScriptedLLM(
        {
            "ask": [
                {
                    "tool_calls": [
                        _call(
                            "kb_save",
                            {
                                "path": "snippets/stripe-idempotency.md",
                                "content": (
                                    "# Stripe webhook idempotency\n"
                                    "Store the event id and skip duplicates."
                                ),
                            },
                        )
                    ]
                }
            ]
        }
    )
    agent.run(
        "Save what we learned about Stripe webhook idempotency to my notes.",
        tools,
        cast(Any, llm),
        store,
        approve=None,
        policy=pol.Policy(tools={"kb_save": "ask"}),
    )

    # 5. An approved comment whose process died while sending it: a person has to settle it
    _seed_interrupted(store, tools)

    # 6. A standup
    rid = rt.create("standup", "since yesterday 00:00")
    rt.execute(
        rid,
        lambda ctx: ctx.step(
            "render",
            "standup",
            {},
            lambda: (
                "**Yesterday**\n"
                "- billing-api: idempotency keys on POST /orders; webhook retries with "
                "backoff\n"
                "- Fixed redis-timeout spikes (index on sessions.user_id)\n"
                "**Today**\n"
                "- Make the Stripe webhook handler idempotent (CI red on PR 57)\n"
                "**Blockers**\n- None"
            ),
        ),
    )

    # 7. Two weeks of LLM spend/latency so the chart and tiles have shape
    rnd, now = random.Random(7), time.time()
    rows = []
    for d in range(14, 0, -1):
        for _ in range(rnd.randint(6, 30)):
            ts = now - d * 86400 + rnd.uniform(9, 18) * 3600
            pin, pout = rnd.randint(800, 6000), rnd.randint(80, 700)
            rows.append(
                (
                    ts,
                    "openrouter",
                    "openai/gpt-4o-mini",
                    1,
                    rnd.lognormvariate(7.0, 0.35),
                    pin,
                    pout,
                    (pin * 0.15 + pout * 0.6) / 1e6,
                    0,
                    None,
                )
            )
    store.db.executemany(
        "INSERT INTO llm_calls (ts,provider,model,ok,latency_ms,prompt_tokens,"
        "completion_tokens,cost_usd,cached,error) VALUES (?,?,?,?,?,?,?,?,?,?)",
        rows,
    )
    store.db.commit()
    mem.index_runs()


def _seed_interrupted(store: Store, tools: list[Tool]) -> None:
    def dies(**_: Any) -> str:
        raise _Killed

    comment = {
        "url": "https://github.com/acme/billing-api/pull/57",
        "body": "The replay test charges twice: the handler never checks the stored event id.",
    }
    llm = cast(Any, ScriptedLLM({"ask": [{"tool_calls": [_call("gh_pr_comment", comment)]}]}))
    question = "Tell the author of PR 57 why CI is red."
    rt = Runtime(store.db)
    rid = agent.run(question, tools, llm, store, policy=pol.Policy()).run_id
    approval = next(a[0] for a in rt.pending_approvals() if a[1] == rid)
    rt.decide(approval, True)
    dying = [replace(t, fn=dies) if t.name == "gh_pr_comment" else t for t in tools]
    with suppress(_Killed):
        agent.resume(rid, dying, llm, store)
    agent.resume(rid, tools, llm, store)  # finds the unfinished write, stops and asks


def _seed_evals(home: Path) -> None:
    hist = [
        {"ts": f"2026-12-0{d}T10:00:00", "pass_rate": r, "per_agent": {}, "prompt": p}
        for d, r, p in [
            (1, 0.7, "66d957c6"),
            (2, 0.9, "e5abaff2"),
            (3, 1.0, "04869e06"),
            (5, 1.0, "7338d188"),
        ]
    ]
    (home / "eval_history.jsonl").write_text(
        "\n".join(json.dumps(h) for h in hist) + "\n", encoding="utf-8"
    )
