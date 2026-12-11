# ruff: noqa: F401,F403,F405
from __future__ import annotations

import contextlib
import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import webbrowser
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, cast

from .. import agent, config, connectors, policy, proactive, runtime, service, standup
from ..db import display_target
from ..events import Tool
from ..gateway import Gateway
from ..mcp_server import Server
from ..store import Store
from .common import (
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
)


def cmd_serve(args) -> int:
    cfg = config.load()

    def on_approved(rid: str) -> None:
        # Background resume on its own connection; the request thread returns at once.
        with Store(cfg.db_target) as store:
            if getattr(args, "demo", False):  # keyless demo: same tools it was seeded with
                from .. import demo

                tools = demo.demo_tools(store, Path(cfg.kb_path))
                gw: Any = demo.DemoLLM()
            else:
                tools, gw = _tools(store, connectors.build(cfg)), Gateway(store)
            try:
                res = service.resume_run(rid, tools, gw, store, _policy())
                print(f"[foreman] run {rid} -> {res.status}", file=sys.stderr)
            except Exception as exc:  # noqa: BLE001 - report, keep serving
                print(f"[foreman] resume {rid} failed: {exc}", file=sys.stderr)

    _app, httpd, url = _start_dashboard(cfg, on_approved, bind=args.bind, port=args.port)
    if args.open:
        import webbrowser

        webbrowser.open(url)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
    return 0



def cmd_demo(args) -> int:
    """Sandboxed, keyless demo: seeds a throwaway home via the real code paths, then serves."""

    from .. import demo

    home = Path(args.home).expanduser().resolve()
    real = (Path.home() / ".foreman").resolve()
    if home == real:
        print("refusing to build the demo over your real ~/.foreman", file=sys.stderr)
        return 2
    paths = demo.build(home)
    os.environ["FOREMAN_HOME"] = str(home)
    print(f"demo sandbox: {paths['home']}  (your real ~/.foreman is untouched)")
    if args.no_serve:
        return 0
    args.demo = True
    return cmd_serve(args)



def cmd_mcp(args) -> int:
    """MCP server: stdio by default, or Streamable HTTP with --http."""
    from .. import auth
    from ..mcp_server import serve_http

    cfg, store, gw, conns = _setup()
    rt = runtime.Runtime(store.db)

    def standup_tool(a: dict, owner: str | None = None) -> str:
        return _standup_text(cfg, gw, conns, a.get("days"), True, store)[0]

    def approvals_tool(a: dict, owner: str | None = None) -> str:
        rows = rt.pending_approvals(owner)
        return (
            "\n".join(f"#{i} run {r} {t} {x}" for i, r, t, x, _ in rows) or "no pending approvals"
        )

    extra = {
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
                "inputSchema": {"type": "object", "properties": {}},
                "annotations": {"readOnlyHint": True},
            },
            approvals_tool,
        ),
    }
    tools = _tools(store, conns)
    srv = Server(tools, rt, _policy(), cast(Any, extra))
    if not getattr(args, "http", False):
        print(f"foreman mcp: {len(tools)} connector tools", file=sys.stderr)
        srv.serve()
        return 0

    token = args.token or os.environ.get("FOREMAN_MCP_TOKEN") or None
    loopback = args.bind in ("127.0.0.1", "localhost", "::1")
    if not loopback and not token and not args.allow_unauthenticated:
        print(
            "error: --http on a non-loopback bind needs --token (or FOREMAN_MCP_TOKEN); "
            "pass --allow-unauthenticated to waive",
            file=sys.stderr,
        )
        return 2
    auth.AuthStore.ensure_schema(store.db)
    httpd = serve_http(srv, args.bind, args.port, token, auth.AuthStore(store.db))
    print(
        f"foreman mcp-http: http://{args.bind}:{httpd.server_address[1]}/mcp "
        f"({len(tools)} connector tools{', token required' if token else ''})",
        file=sys.stderr,
    )
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
    return 0



def cmd_proxy(args) -> int:
    """Wrap a downstream stdio MCP server behind Foreman policy/approvals.

    The downstream command (after --) is operator-supplied, runs directly
    without a shell at this process's privileges, and is logged to stderr
    only -- never to the audit log (CLI args may embed secrets).
    """
    from ..mcp_proxy import ProxyServer, StdioMCPClient

    cfg = config.load()
    downstream_cmd = list(getattr(args, "downstream", []) or [])
    if downstream_cmd and downstream_cmd[0] == "--":
        downstream_cmd = downstream_cmd[1:]
    if not downstream_cmd:
        print(
            "error: provide a downstream command after --, "
            "e.g. foreman proxy -- npx -y @mcp/server-filesystem /tmp",
            file=sys.stderr,
        )
        return 2
    policy_path = Path(args.policy).expanduser() if args.policy else config.home() / "policy.toml"
    loaded_policy = policy.load(policy_path)
    audit_path = (
        Path(args.audit_log).expanduser()
        if getattr(args, "audit_log", None)
        else (config.home() / "logs" / "mcp-proxy.jsonl")
    )
    output_limit = getattr(args, "output_limit", 64 * 1024)
    response_timeout = getattr(args, "response_timeout", 300.0)
    if response_timeout is not None and response_timeout <= 0:
        response_timeout = None
    store = Store(cfg.db_target)
    _OPEN.append(store)
    rt = runtime.Runtime(store.db)
    downstream = StdioMCPClient(downstream_cmd, response_timeout=response_timeout)
    downstream.start()
    proxy = ProxyServer(
        downstream, rt, loaded_policy, output_limit=output_limit, audit_path=audit_path
    )

    httpd = None
    if getattr(args, "dashboard", False):

        def on_approved(rid: str) -> None:
            try:
                # proxy runs are resumed by the proxy process (owns downstream stdio)
                info = rt.get(rid)
                if info.agent == "mcp_proxy_tool":
                    proxy.resume_run(rid)
                else:
                    with Store(cfg.db_target) as store2:
                        tools, gw = _tools(store2, connectors.build(cfg)), Gateway(store2)
                        service.resume_run(rid, tools, gw, store2, loaded_policy)
            except Exception as exc:  # noqa: BLE001
                print(f"[foreman-proxy] resume {rid} failed: {exc}", file=sys.stderr)

        _app, httpd, _url = _start_dashboard(cfg, on_approved, bind=args.bind, port=args.port)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()

    print(f"foreman proxy: wrapping {' '.join(downstream_cmd)}", file=sys.stderr)
    try:
        proxy.serve()
        return 0
    except KeyboardInterrupt:
        return 0
    finally:
        proxy.stop_watcher()
        if httpd is not None:
            httpd.server_close()
        downstream.close()


