"""foreman CLI.

foreman connectors                 which connectors are live, and why not
foreman standup [--days N] [--no-llm] [--copy]
foreman ask "question" [--yes|--detach|--queue]  durable tool-using agent run
foreman do "goal" [--agent X] [--file F] [--queue]  multi-agent: planner + specialists
foreman worker [--once] [--concurrency N]  execute queued runs (ask/do --queue)
foreman queue                              show queued runs
foreman runs | show <id> | resume <id>     inspect / continue runs
foreman approvals | approve <n> [--resume] | deny <n>
foreman confirm <run> yes|no|retry         resolve a write interrupted by a crash
foreman watch [--once]             proactive alerts + daily standup
foreman stats                      LLM cost/latency per provider, recent runs
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, closing, contextmanager
from dataclasses import asdict
from datetime import datetime, timedelta
from http.server import ThreadingHTTPServer
from typing import TYPE_CHECKING

from .. import agent, config, connectors, policy, runtime, standup
from ..errors import CannotResume, UserError
from ..events import Event, Tool
from ..gateway import Gateway
from ..mcp_server import Server
from ..shaping import whole_number
from ..store import Store

if TYPE_CHECKING:
    from ..dashboard import App
    from ..memory import Memory

_OPEN: list[Store] = []
MAX_LOOKBACK_DAYS = 3650


def _setup() -> tuple[config.Config, Store, Gateway, list[connectors.Connector]]:
    cfg = config.load()
    store = Store(cfg.db_target)
    _OPEN.append(store)
    return cfg, store, Gateway(store), connectors.build(cfg)


def _standup_body(
    conns: list[connectors.Connector], collect_input: dict, use_llm: bool, gw: Gateway, state: dict
) -> Callable[[runtime.Context], str]:
    """The journaled standup. Everything `write` needs comes from the journal, so a run that
    stopped after collecting can be resumed."""
    since = datetime.fromisoformat(collect_input["since"])

    def body(ctx: runtime.Context) -> str:
        def collect() -> dict:
            events, errors = connectors.gather([c for c in conns if c.name != "kb"], since)
            rows = [{**asdict(e), "when": e.when.isoformat()} for e in events]
            return {"events": rows, "errors": errors}

        found = ctx.step("collect", "connectors", collect_input, collect)
        state["errors"] = found["errors"]

        def write() -> str:
            events = [
                Event(**{**e, "when": datetime.fromisoformat(e["when"])}) for e in found["events"]
            ]
            costs = gw.for_run(ctx.rid) if hasattr(gw, "for_run") else gw
            text, state["mode"] = standup.write(events, costs, use_llm)
            return text

        return ctx.step("llm" if use_llm else "render", "standup", {"use_llm": use_llm}, write)

    return body


def _standup_text(
    cfg: config.Config,
    gw: Gateway,
    conns: list[connectors.Connector],
    days: float | None,
    use_llm: bool,
    store: Store | None = None,
    owner: str | None = None,
) -> tuple[str, str, dict]:
    """Collect + write, as a journaled run when a store is given (so it shows in the
    dashboard with a step timeline)."""
    now = datetime.now().astimezone()
    since = now - timedelta(days=days) if days else standup.since_default(now)
    state: dict = {}
    body = _standup_body(
        conns, {"since": since.isoformat(), "use_llm": use_llm}, use_llm, gw, state
    )
    title = f"since {since:%Y-%m-%d %H:%M}"
    if store is None:
        import sqlite3

        with closing(sqlite3.connect(":memory:")) as mem:
            rt = runtime.Runtime(mem)
            run_info = rt.execute(rt.create("standup", title), body)
    else:
        rt = runtime.Runtime(store.db)
        run_info = rt.execute(rt.create("standup", title, owner=owner or cfg.owner or None), body)
    if run_info.status != runtime.DONE:
        raise RuntimeError(run_info.error)
    return (
        str(run_info.output or ""),
        str(state.get("mode", "plain")),
        dict(state.get("errors", {})),
    )


def resume_standup(rid: str, gw: Gateway, store: Store) -> None:
    """Continue a standup run with the period it was started for."""
    rt = runtime.Runtime(store.db)
    row = store.db.execute(
        "SELECT input, output FROM steps WHERE run_id=? AND seq=0", (rid,)
    ).fetchone()
    if row:
        asked = json.loads(row[0])
        old = (json.loads(row[1]) if row[1] else {}).get("events") or []
        if "since" not in asked or any(not isinstance(e, dict) for e in old):
            raise CannotResume(f"run {rid} is from an older version; run `foreman standup` again")
    else:
        started = datetime.fromtimestamp(rt.get(rid).created).astimezone()
        asked = {"since": standup.since_default(started).isoformat(), "use_llm": True}
    use_llm = bool(asked.get("use_llm", True))
    rt.execute(rid, _standup_body(connectors.build(config.load()), asked, use_llm, gw, {}))


def _copy_to_clipboard(text: str) -> bool:
    """Copy via argv list, never a shell string (L6). False if the tool is missing."""
    cmd = ["clip"] if sys.platform == "win32" else ["pbcopy"]
    try:
        subprocess.run(cmd, input=text.encode(), check=False, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return False
    return True


def _auto_approve_allowed() -> bool:
    """--yes needs an explicit opt-in so a stray flag in CI cannot auto-approve writes (M6)."""
    return os.environ.get("FOREMAN_ALLOW_AUTO_APPROVE") == "1"


def _yes_refused(args: argparse.Namespace) -> bool:
    if getattr(args, "yes", False) and not _auto_approve_allowed():
        print(
            "error: --yes auto-approves write tools; set FOREMAN_ALLOW_AUTO_APPROVE=1 to allow it",
            file=sys.stderr,
        )
        return True
    return False


def _ask_approval(tool: Tool, args: dict) -> bool:
    print(f"\n>>> {tool.name} wants to run with:\n{json.dumps(args, indent=2)}")
    return input("Approve? [y/N] ").strip().lower() == "y"


def _memory(store: Store) -> Memory:
    from ..memory import Memory, default_embedder

    return Memory(store.db, default_embedder(), operator=config.load().owner)


def _tools(store: Store, conns: list[connectors.Connector]) -> list[Tool]:
    """Connector tools + memory search (when anything is indexed)."""
    tools = connectors.all_tools(conns)
    mem = _memory(store)
    if mem.stats()["chunks"]:
        tools.append(mem.tool())
    return tools


def _policy() -> policy.Policy:
    rules = policy.load(config.home() / "policy.toml")
    rules.operator = config.load().owner
    return rules


def _print_result(res: agent.AgentResult) -> int:
    for step in res.trace:
        print(f"  > {step['tool']}({json.dumps(step['args'])[:80]})", file=sys.stderr)
    print(res.answer)
    print(f"[run {res.run_id}: {res.status}]", file=sys.stderr)
    if res.status == runtime.WAITING:
        print("  see `foreman approvals`, then `foreman approve <id> --resume`", file=sys.stderr)
    return 0 if res.ok or res.status == runtime.WAITING else 1


def _print_plan(rt: runtime.Runtime, rid: str) -> None:
    for seq, kind, name, status, _out in rt.steps(rid):
        if kind == "agent":
            child = rt.db.execute(
                "SELECT input FROM steps WHERE run_id=? AND seq=?", (rid, seq)
            ).fetchone()[0]
            cid = json.loads(child)["child"]
            print(f"  [{status}] {name} (run {cid})", file=sys.stderr)
            for t in agent._result(rt, cid).trace:
                print(f"      > {t['tool']}({json.dumps(t['args'])[:70]})", file=sys.stderr)


def _start_dashboard(
    cfg: config.Config, on_approved: Callable[[str], None], *, bind: str, port: int
) -> tuple[App, ThreadingHTTPServer, str]:
    from .. import auth, dashboard

    oidc = auth.OIDC.from_env(cfg)
    if oidc is not None and oidc.allowed is None:
        raise UserError(
            "say who may sign in: set oidc_allowed in config.toml or FOREMAN_OIDC_ALLOWED, e.g. "
            "me@example.com or @example.com (* = everyone the provider signs in)"
        )
    app = dashboard.App(cfg.db_target, config.home(), on_approved, oidc=oidc)
    app.sign_in = oidc is not None
    if bind not in ("127.0.0.1", "localhost"):
        print(
            f"warning: listening on {bind}; the API is still guarded by the Host "
            f"allowlist and the per-launch token",
            file=sys.stderr,
        )
    httpd = dashboard.serve(app, port, bind)
    url = f"http://127.0.0.1:{httpd.server_address[1]}/"
    if app.oidc:
        print(
            f"Foreman dashboard: {url}  (OIDC login via {app.oidc.issuer}; Ctrl+C to stop)",
            file=sys.stderr,
        )
    else:
        print(f"Foreman dashboard: {url}  (Ctrl+C to stop)", file=sys.stderr)
    return app, httpd, url


def _mcp_calls(
    cfg: config.Config, conns: list[connectors.Connector], rules: policy.Policy
) -> Callable[[], AbstractContextManager[Server]]:
    """`Server.open_call` for the HTTP server: a Server on its own DB connection, so one
    request's slow tool does not hold up the others. Connectors are stateless and shared."""

    @contextmanager
    def open_call() -> Iterator[Server]:
        with Store(cfg.db_target) as store:
            rt, gw = runtime.Runtime(store.db), Gateway(store)
            extra = _make_mcp_extra_tools(cfg, rt, gw, conns, store)
            yield Server(lambda: _tools(store, conns), rt, rules, extra)

    return open_call


def _make_mcp_extra_tools(
    cfg: config.Config,
    rt: runtime.Runtime,
    gw: Gateway,
    conns: list[connectors.Connector],
    store: Store,
) -> dict[str, tuple[dict, Callable[..., str]]]:
    """Create the extra MCP tools (foreman_standup, foreman_approvals) for the MCP server."""

    def standup_tool(a: dict, owner: str | None = None) -> str:
        days = a.get("days")
        if days is not None and (
            isinstance(days, bool)
            or not isinstance(days, (int, float))
            or not 0 <= days <= MAX_LOOKBACK_DAYS
        ):
            raise ValueError(f"days must be a number from 0 to {MAX_LOOKBACK_DAYS}, not {days!r}")
        who = {"owner": owner} if owner else {}
        return _standup_text(cfg, gw, conns, days, True, store, **who)[0]

    def approvals_tool(a: dict, owner: str | None = None) -> str:
        # Support pagination: limit (default 50) and offset (default 0)
        limit = whole_number(a.get("limit", 50), "limit", 1, 200)
        offset = whole_number(a.get("offset", 0), "offset", 0, 2**31)
        page = rt.pending_approvals(owner, limit, offset)
        total = rt.pending_count(owner)
        if not page:
            return "no pending approvals"
        lines = "\n".join(f"#{i} run {r} {t} {x}" for i, r, t, x, _ in page)
        if total > offset + limit:
            lines += f"\n... ({total} total, showing {offset + 1}-{offset + len(page)})"
        return lines

    return {
        "foreman_standup": (
            {
                "name": "foreman_standup",
                "description": "Draft the user's daily standup from git, GitHub "
                "and Jira activity (Yesterday/Today/Blockers).",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "days": {
                            "type": "number",
                            "description": "look back N days; default previous workday",
                        }
                    },
                },
                "annotations": {"readOnlyHint": True},
            },
            standup_tool,
        ),
        "foreman_approvals": (
            {
                "name": "foreman_approvals",
                "description": "List actions waiting for the user's approval.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "limit": {
                            "type": "integer",
                            "description": "Maximum number of approvals to return (default: 50)",
                            "default": 50,
                            "minimum": 1,
                            "maximum": 200,
                        },
                        "offset": {
                            "type": "integer",
                            "description": "Number of approvals to skip (default: 0)",
                            "default": 0,
                            "minimum": 0,
                        },
                    },
                },
                "annotations": {"readOnlyHint": True},
            },
            approvals_tool,
        ),
    }
