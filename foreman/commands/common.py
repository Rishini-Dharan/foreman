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

import json
import os
import subprocess
import sys
from contextlib import closing, contextmanager
from datetime import datetime, timedelta

from .. import agent, config, connectors, policy, runtime, standup
from ..events import Tool
from ..gateway import Gateway
from ..mcp_server import Server
from ..store import Store

_OPEN: list[Store] = []


def _setup():
    cfg = config.load()
    store = Store(cfg.db_target)
    _OPEN.append(store)
    return cfg, store, Gateway(store), connectors.build(cfg)


def _standup_text(
    cfg, gw, conns, days: float | None, use_llm: bool, store: Store | None = None
) -> tuple[str, str, dict]:
    """Collect + write, as a journaled run when a store is given (so it shows in the
    dashboard with a step timeline)."""
    now = datetime.now().astimezone()
    since = now - timedelta(days=days) if days else standup.since_default(now)
    state: dict = {}

    def body(ctx) -> str:
        def collect():
            events, errors = connectors.gather([c for c in conns if c.name != "kb"], since)
            state.update(events=events, errors=errors)
            return {"events": [e.line() for e in events], "errors": errors}

        ctx.step("collect", "connectors", {"since": since.isoformat()}, collect)

        def write():
            text, mode = standup.write(state.get("events", []), gw, use_llm)
            state["mode"] = mode
            return text

        return ctx.step("llm" if use_llm else "render", "standup", {"use_llm": use_llm}, write)

    if store is None:
        import sqlite3

        with closing(sqlite3.connect(":memory:")) as mem:
            rt = runtime.Runtime(mem)
            info = rt.execute(rt.create("standup", f"since {since:%Y-%m-%d %H:%M}"), body)
    else:
        rt = runtime.Runtime(store.db)
        info = rt.execute(rt.create("standup", f"since {since:%Y-%m-%d %H:%M}"), body)
    if info.status != runtime.DONE:
        raise RuntimeError(info.error)
    return str(info.output or ""), str(state.get("mode", "plain")), dict(state.get("errors", {}))


def _copy_to_clipboard(text: str) -> bool:
    """Copy via argv list, never a shell string (L6). False if the tool is missing."""
    cmd = ["clip"] if sys.platform == "win32" else ["pbcopy"]
    try:
        subprocess.run(cmd, input=text.encode(), check=False)
    except (OSError, subprocess.SubprocessError):
        return False
    return True


def _auto_approve_allowed() -> bool:
    """--yes needs an explicit opt-in so a stray flag in CI cannot auto-approve writes (M6)."""
    return os.environ.get("FOREMAN_ALLOW_AUTO_APPROVE") == "1"


def _yes_refused(args) -> bool:
    if getattr(args, "yes", False) and not _auto_approve_allowed():
        print(
            "error: --yes auto-approves write tools; set FOREMAN_ALLOW_AUTO_APPROVE=1 to allow it",
            file=sys.stderr,
        )
        return True
    return False


def _ask_approval(tool: Tool, args: dict) -> bool:
    print(f"\n>>> {tool.name} wants to run with:\n{json.dumps(args, indent=2)[:1500]}")
    return input("Approve? [y/N] ").strip().lower() == "y"


def _memory(store: Store):
    from ..memory import Memory, default_embedder

    return Memory(store.db, default_embedder())


def _tools(store: Store, conns) -> list[Tool]:
    """Connector tools + memory search (when anything is indexed)."""
    tools = connectors.all_tools(conns)
    mem = _memory(store)
    if mem.stats()["chunks"]:
        tools.append(mem.tool())
    return tools


def _policy():
    return policy.load(config.home() / "policy.toml")


def _print_result(res) -> int:
    for step in res.trace:
        print(f"  > {step['tool']}({json.dumps(step['args'])[:80]})", file=sys.stderr)
    print(res.answer)
    print(f"[run {res.run_id}: {res.status}]", file=sys.stderr)
    if res.status == runtime.WAITING:
        print("  see `foreman approvals`, then `foreman approve <id> --resume`", file=sys.stderr)
    return 0 if res.ok or res.status == runtime.WAITING else 1


def _print_plan(rt, rid: str) -> None:
    for seq, kind, name, status, _out in rt.steps(rid):
        if kind == "agent":
            child = rt.db.execute(
                "SELECT input FROM steps WHERE run_id=? AND seq=?", (rid, seq)
            ).fetchone()[0]
            cid = json.loads(child)["child"]
            print(f"  [{status}] {name} (run {cid})", file=sys.stderr)
            for t in agent._result(rt, cid).trace:
                print(f"      > {t['tool']}({json.dumps(t['args'])[:70]})", file=sys.stderr)


def _start_dashboard(cfg, on_approved, *, bind: str, port: int):
    from .. import auth, dashboard

    app = dashboard.App(cfg.db_target, config.home(), on_approved, oidc=auth.OIDC.from_env(cfg))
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


def _mcp_calls(cfg, conns, rules: policy.Policy):
    """`Server.open_call` for the HTTP server: a Server on its own DB connection, so one
    request's slow tool does not hold up the others. Connectors are stateless and shared."""

    @contextmanager
    def open_call():
        with Store(cfg.db_target) as store:
            rt, gw = runtime.Runtime(store.db), Gateway(store)
            extra = _make_mcp_extra_tools(cfg, rt, gw, conns, store)
            yield Server(_tools(store, conns), rt, rules, extra)

    return open_call


def _make_mcp_extra_tools(cfg, rt, gw, conns, store):
    """Create the extra MCP tools (foreman_standup, foreman_approvals) for the MCP server."""

    def standup_tool(a: dict, owner: str | None = None) -> str:
        return _standup_text(cfg, gw, conns, a.get("days"), True, store)[0]

    def approvals_tool(a: dict, owner: str | None = None) -> str:
        # Support pagination: limit (default 50) and offset (default 0)
        limit = a.get("limit", 50)
        offset = a.get("offset", 0)
        rows = rt.pending_approvals(owner)
        total = len(rows)
        page = rows[offset : offset + limit]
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
