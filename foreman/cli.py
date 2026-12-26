"""foreman CLI.

foreman connectors                 which connectors are live, and why not
foreman standup [--days N] [--no-llm] [--copy]
foreman ask \"question\" [--yes|--detach|--queue]  durable tool-using agent run
foreman do \"goal\" [--agent X] [--file F] [--queue]  multi-agent: planner + specialists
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
import subprocess as subprocess  # noqa: F401  # re-export for tests/monkeypatching
import sys
from pathlib import Path

# Compat: re-export command handlers/helpers from the split commands package.
from .commands.cli_commands import (  # noqa: F401
    _OPEN,
    _ask_approval,
    _auto_approve_allowed,
    _copy_to_clipboard,
    _memory,
    _policy,
    _print_plan,
    _print_result,
    _setup,
    _standup_text,
    _start_dashboard,
    _tools,
    _yes_refused,
    cmd_approvals,
    cmd_ask,
    cmd_confirm,
    cmd_connectors,
    cmd_decide,
    cmd_demo,
    cmd_do,
    cmd_eval,
    cmd_mcp,
    cmd_mcp_install_startup,
    cmd_mcp_serve,
    cmd_mcp_uninstall_startup,
    cmd_memory,
    cmd_proxy,
    cmd_prune,
    cmd_queue,
    cmd_resume,
    cmd_runs,
    cmd_serve,
    cmd_show,
    cmd_standup,
    cmd_stats,
    cmd_token,
    cmd_watch,
    cmd_worker,
)
from .commands.common import MAX_LOOKBACK_DAYS
from .errors import UserError


def _days(text: str) -> float:
    days = float(text)
    if not days >= 1:
        raise argparse.ArgumentTypeError("must be at least 1")
    return days


def _lookback(text: str) -> float:
    days = float(text)
    if not 0 <= days <= MAX_LOOKBACK_DAYS:
        raise argparse.ArgumentTypeError(f"must be from 0 to {MAX_LOOKBACK_DAYS}")
    return days


def _lifetime(text: str) -> float:
    days = float(text)
    if not 0 <= days <= 36500:
        raise argparse.ArgumentTypeError("must be from 0 (never expires) to 36500")
    return days


def _confirm(args: argparse.Namespace) -> int:
    from . import config, runtime
    from .store import Store

    with Store(config.load().db_target) as store:
        runtime.Runtime(store.db).get(args.run_id)  # an unknown run is an error
    return cmd_confirm(args)


def _steps(text: str) -> int:
    steps = int(text)
    if steps < 1:
        raise argparse.ArgumentTypeError("must be at least 1")
    return steps


def _add_agent_commands(sub: argparse._SubParsersAction) -> None:
    """Start agent work: standup, ask, do, worker, resume."""
    sub.add_parser("connectors").set_defaults(fn=cmd_connectors)
    s = sub.add_parser("standup")
    s.add_argument("--days", type=_lookback, help="look back N days (default: previous workday)")
    s.add_argument("--no-llm", action="store_true")
    s.add_argument("--copy", action="store_true")
    s.set_defaults(fn=cmd_standup)
    a = sub.add_parser("ask")
    a.add_argument("question")
    a.add_argument(
        "--yes",
        action="store_true",
        help="auto-approve write tools (requires FOREMAN_ALLOW_AUTO_APPROVE=1)",
    )
    a.add_argument(
        "--detach", action="store_true", help="don't prompt: suspend the run on approvals"
    )
    a.add_argument(
        "--queue",
        action="store_true",
        help="enqueue the run and exit; `foreman worker` executes it",
    )
    a.set_defaults(fn=cmd_ask)
    from .team import SPECIALISTS

    do = sub.add_parser("do", help="multi-agent: plan a goal across specialist agents")
    do.add_argument("goal")
    do.add_argument("--agent", choices=sorted(SPECIALISTS), help="skip the planner")
    do.add_argument("--file", help="attach a file (e.g. meeting transcript)")
    do.add_argument(
        "--yes",
        action="store_true",
        help="auto-approve write tools (requires FOREMAN_ALLOW_AUTO_APPROVE=1)",
    )
    do.add_argument("--detach", action="store_true")
    do.add_argument(
        "--queue",
        action="store_true",
        help="enqueue the run and exit; `foreman worker` executes it",
    )
    do.set_defaults(fn=cmd_do)
    wk = sub.add_parser("worker", help="execute queued runs (ask/do --queue) from a thread pool")
    wk.add_argument("--once", action="store_true", help="drain the queue, then exit")
    wk.add_argument("--concurrency", type=int, default=1)
    wk.add_argument("--poll", type=float, default=0.5, help="idle poll interval in seconds")
    wk.set_defaults(fn=cmd_worker)
    sub.add_parser("queue", help="show queued runs").set_defaults(fn=cmd_queue)
    r = sub.add_parser("resume")
    r.add_argument("run_id")
    r.add_argument("--detach", action="store_true")
    r.set_defaults(fn=cmd_resume)
    for cmd in (a, do, r):
        cmd.add_argument(
            "--max-steps",
            type=_steps,
            help="model turns before the run stops (default: max_steps in config.toml, 8)",
        )


def _add_run_commands(sub: argparse._SubParsersAction) -> None:
    """Inspect runs and decide what they wait for."""
    rs = sub.add_parser("runs")
    rs.add_argument("-n", type=int, default=20)
    rs.set_defaults(fn=cmd_runs)
    sh = sub.add_parser("show")
    sh.add_argument("run_id")
    sh.set_defaults(fn=cmd_show)
    sub.add_parser("approvals").set_defaults(fn=cmd_approvals)
    for name in ("approve", "deny"):
        d = sub.add_parser(name)
        d.add_argument("approval_id", type=int)
        d.add_argument("--resume", action="store_true")
        d.set_defaults(fn=cmd_decide)
    cf = sub.add_parser("confirm")
    cf.add_argument("run_id")
    cf.add_argument(
        "happened",
        choices=["yes", "no", "retry"],
        help="yes: it happened; no: it did not, skip it; retry: it did not, send it",
    )
    cf.add_argument("--resume", action="store_true", help="continue the run right away")
    cf.set_defaults(fn=_confirm)


def _add_upkeep_commands(sub: argparse._SubParsersAction) -> None:
    """Alerts, costs, cleaning up and API tokens."""
    w = sub.add_parser("watch")
    w.add_argument("--once", action="store_true")
    w.set_defaults(fn=cmd_watch)
    sub.add_parser("stats").set_defaults(fn=cmd_stats)
    pr = sub.add_parser("prune", help="delete old finished runs and stale cache entries")
    pr.add_argument("--days", type=_days, default=90, help="keep this many days (default: 90)")
    pr.add_argument("--dry-run", action="store_true", help="only show what would be deleted")
    pr.set_defaults(fn=cmd_prune)
    tk = sub.add_parser("token", help="create/list/revoke API tokens (hashed at rest)")
    tks = tk.add_subparsers(dest="token_cmd", required=True)
    tc = tks.add_parser("create")
    tc.add_argument("--name", required=True)
    tc.add_argument(
        "--sub", help="user id the token acts for (default: `owner` in config.toml, else local)"
    )
    tc.add_argument("--scopes", default="read,run", help="add approve to let it decide approvals")
    tc.add_argument(
        "--expires-days", type=_lifetime, default=90, help="default: 90; 0 = it never expires"
    )
    tl = tks.add_parser("list")
    tl.add_argument("--sub")
    tr = tks.add_parser("revoke")
    tr.add_argument("id")
    tk.set_defaults(fn=cmd_token)


def _add_mcp_commands(sub: argparse._SubParsersAction) -> None:
    """Serve tools to MCP clients, or wrap another MCP server."""
    mcp = sub.add_parser("mcp", help="run as an MCP server (stdio; --http for Streamable HTTP)")
    mcp.add_argument("--http", action="store_true", help="serve over HTTP instead of stdio")
    mcp.add_argument("--port", type=int, help="default: `mcp_port` in config.toml, else 8766")
    mcp.add_argument("--bind", default="127.0.0.1", help="0.0.0.0 inside Docker only")
    mcp.add_argument("--token", default=None, help="bearer token (default: $FOREMAN_MCP_TOKEN)")
    mcp.add_argument(
        "--allow-unauthenticated",
        action="store_true",
        help="waive the token requirement for non-loopback binds",
    )
    mcp.set_defaults(fn=cmd_mcp)

    # Shared MCP server (one per machine, all sessions connect to it)
    from .commands.mcp_serve import add_mcp_serve_parser

    add_mcp_serve_parser(sub)

    px = sub.add_parser(
        "proxy", help="wrap a downstream stdio MCP server behind Foreman policy/approvals"
    )
    px.add_argument("--policy", help="path to policy.toml (default: $FOREMAN_HOME/policy.toml)")
    px.add_argument("--dashboard", action="store_true", help="start local approval dashboard")
    px.add_argument("--port", type=int, default=8765)
    px.add_argument("--bind", default="127.0.0.1", help="dashboard bind (default: 127.0.0.1)")
    px.add_argument(
        "--audit-log", help="JSONL audit log path (default: $FOREMAN_HOME/logs/mcp-proxy.jsonl)"
    )
    px.add_argument(
        "--output-limit",
        type=int,
        default=64 * 1024,
        help="max chars for proxied tool output (default: 65536)",
    )
    px.add_argument(
        "--response-timeout",
        type=float,
        default=300.0,
        help="seconds to wait for each downstream response (default: 300; 0 disables)",
    )
    px.add_argument(
        "downstream", nargs=argparse.REMAINDER, help="downstream MCP server command (after --)"
    )
    px.set_defaults(fn=cmd_proxy)


def _add_local_commands(sub: argparse._SubParsersAction) -> None:
    """Memory search, the dashboard, the demo and evals."""
    mm = sub.add_parser("memory", help="hybrid search over notes and past runs")
    mm.add_argument("action", choices=["index", "search", "stats"])
    mm.add_argument("query", nargs="*")
    mm.add_argument("-k", type=int, default=6)
    mm.set_defaults(fn=cmd_memory)
    sv = sub.add_parser("serve", help="local dashboard")
    sv.add_argument("--port", type=int, default=8765)
    sv.add_argument("--open", action="store_true")
    sv.add_argument("--bind", default="127.0.0.1", help="0.0.0.0 inside Docker only")
    sv.set_defaults(fn=cmd_serve)
    dm = sub.add_parser("demo", help="sandboxed demo with sample data; no keys needed")
    dm.add_argument("--home", default=str(Path.home() / ".foreman-demo"))
    dm.add_argument("--port", type=int, default=8765)
    dm.add_argument("--bind", default="127.0.0.1")
    dm.add_argument("--open", action="store_true")
    dm.add_argument("--no-serve", action="store_true", help="only build the sandbox")
    dm.add_argument(
        "--public", action="store_true", help="host it as a website: a private copy per visitor"
    )
    dm.set_defaults(fn=cmd_demo)
    ev = sub.add_parser("eval", help="run eval cases; offline replay by default")
    ev.add_argument("--agent", choices=["standup", "ask", "plan"])
    ev.add_argument("--dir", default="evals")
    ev.add_argument("--record", action="store_true", help="call the real LLM, overwrite tape")
    ev.add_argument("--live", action="store_true", help="replay, record only what's missing")
    ev.add_argument("--judge", action="store_true", help="add LLM-judge scores")
    ev.add_argument("--json", help="write full report here")
    ev.add_argument("--update-baseline", action="store_true")
    ev.add_argument(
        "--repeat",
        type=_steps,
        default=1,
        help="with --record: run N times, report per-case k/N (pass^N)",
    )
    ev.set_defaults(fn=cmd_eval)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="foreman", description="Personal engineering agents.")
    sub = p.add_subparsers(dest="cmd", required=True)
    _add_agent_commands(sub)
    _add_run_commands(sub)
    _add_upkeep_commands(sub)
    _add_mcp_commands(sub)
    _add_local_commands(sub)
    return p


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):  # Windows consoles default to cp1252
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    args = build_parser().parse_args(argv)
    try:
        return args.fn(args)
    except UserError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    finally:
        while _OPEN:
            _OPEN.pop().close()


if __name__ == "__main__":
    raise SystemExit(main())
