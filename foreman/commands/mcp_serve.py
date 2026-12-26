"""Shared MCP server command: runs one HTTP server per machine for all sessions."""

from __future__ import annotations

import argparse
import hashlib
import http.client
import os
import signal
import subprocess
import sys
import tempfile
import threading
from pathlib import Path
from xml.sax.saxutils import escape

from .. import auth, config, connectors, runtime
from ..db import display_target
from ..fetch import send
from ..gateway import Gateway
from ..mcp_server import Server, check_port_free, serve_http
from ..store import Store
from .common import _make_mcp_extra_tools, _mcp_calls, _policy, _tools


def _is_our_server(host: str, port: int, token: str) -> bool:
    """Check if the server on the given port is a Foreman MCP server by hitting /healthz."""
    url = f"http://{host}:{port}/healthz"
    try:
        send(url, headers={"Authorization": f"Bearer {token}"}, timeout=2)
    except (http.client.HTTPException, ValueError, OSError):  # OSError covers HTTP errors
        return False
    return True


def cmd_mcp_serve(args: argparse.Namespace) -> int:
    """Run the shared MCP HTTP server in the foreground.

    Idempotent: if a server is already running on the configured port, exits with a message.
    Generates a per-install bearer token on first run (stored in $FOREMAN_HOME/mcp_token).
    """
    if getattr(args, "home", None):  # a scheduled task has no FOREMAN_HOME of its own
        os.environ["FOREMAN_HOME"] = args.home

    # Load config with error handling
    try:
        cfg = config.load()
    except Exception as e:
        print(f"foreman mcp-serve: failed to load config: {e}", file=sys.stderr)
        return 1

    # args > config > env > default (the last two are in config.py)
    port = args.port or cfg.mcp_port
    host = args.bind

    # Get or create the bearer token
    try:
        token = cfg.get_or_create_mcp_token()
    except Exception as e:
        print(f"foreman mcp-serve: failed to get/create MCP token: {e}", file=sys.stderr)
        return 1
    token_file = cfg.mcp_token_file
    print(f"foreman mcp-serve: using token from {token_file}", file=sys.stderr)

    # Idempotent check: is something already listening on this port?
    if not check_port_free(host, port):
        # Verify it's actually our server by hitting /healthz
        if _is_our_server(host, port, token):
            print(
                f"foreman mcp-serve: port {port} on {host} is already running "
                "a Foreman MCP server. Exiting.",
                file=sys.stderr,
            )
            return 0
        else:
            print(
                f"foreman mcp-serve: port {port} on {host} is in use by another process. Exiting.",
                file=sys.stderr,
            )
            return 1

    # Build the server components with error handling
    try:
        store = Store(cfg.db_target)
    except Exception as e:
        print(
            f"foreman mcp-serve: failed to open database ({display_target(cfg.db_target)}): {e}",
            file=sys.stderr,
        )
        return 1

    try:
        rt = runtime.Runtime(store.db)
    except Exception as e:
        print(f"foreman mcp-serve: failed to initialize runtime: {e}", file=sys.stderr)
        store.close()
        return 1

    try:
        auth.AuthStore.ensure_schema(store.db)
    except Exception as e:
        print(f"foreman mcp-serve: failed to ensure auth schema: {e}", file=sys.stderr)
        store.close()
        return 1

    gw = Gateway(store)
    conns = connectors.build(cfg)
    tools = _tools(store, conns)

    extra = _make_mcp_extra_tools(cfg, rt, gw, conns, store)

    rules = _policy()
    srv = Server(tools, rt, rules, extra)
    srv.open_call = _mcp_calls(cfg, conns, rules)

    # Ensure auth schema for fm_... tokens
    auth.AuthStore.ensure_schema(store.db)

    # Set up shutdown handling
    shutdown_event = threading.Event()

    def _signal_handler(signum, frame) -> None:
        shutdown_event.set()

    # Handle SIGTERM (service stop) and SIGINT (Ctrl+C)
    signal.signal(signal.SIGTERM, _signal_handler)
    if hasattr(signal, "SIGBREAK"):  # Windows
        signal.signal(signal.SIGBREAK, _signal_handler)
    signal.signal(signal.SIGINT, _signal_handler)

    print(
        f"foreman mcp-serve: starting on http://{host}:{port}/mcp "
        f"({len(tools)} connector tools, token required)",
        file=sys.stderr,
    )

    # Run in foreground
    serve_http(
        srv,
        host,
        port,
        token,
        auth.token_store(store.db, cfg),
        foreground=True,
        shutdown_event=shutdown_event,
    )

    print("foreman mcp-serve: stopped", file=sys.stderr)
    return 0


def _schtasks(cmd: list[str]) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=30)
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(cmd, 1, "", "schtasks did not answer in 30 seconds")


def _make_task_name() -> str:
    """Generate a unique task name based on FOREMAN_HOME to support multiple instances."""
    home = config.home()
    # Use a short hash of the home path to differentiate instances
    suffix = hashlib.sha256(str(home).encode()).hexdigest()[:8]
    return f"ForemanMCPServer_{suffix}"


def _build_mcp_serve_cmd(port: int, host: str) -> list[str]:
    """Build the command to run foreman mcp-serve."""
    foreman_exe = sys.executable
    if foreman_exe.endswith("python.exe") or foreman_exe.endswith("pythonw.exe"):
        # Running from source - use the module
        cmd = [foreman_exe, "-m", "foreman.cli", "mcp-serve", "--port", str(port), "--bind", host]
    else:
        # Running from installed package
        cmd = [foreman_exe, "mcp-serve", "--port", str(port), "--bind", host]
    if os.environ.get("FOREMAN_HOME"):
        cmd += ["--home", str(config.home().resolve())]
    return cmd


def _quote_cmd(cmd: list[str]) -> str:
    """Quote a command list for schtasks /TR, which runs it through cmd.exe.

    shlex.quote uses single quotes, which cmd.exe does not understand, so a path
    with spaces (e.g. "Program Files") would make the scheduled task fail to start.
    """
    return subprocess.list2cmdline(cmd)


_TASK_XML = """<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <Triggers><LogonTrigger><UserId>{user}</UserId></LogonTrigger></Triggers>
  <Principals><Principal id="Author">
    <UserId>{user}</UserId>
    <LogonType>InteractiveToken</LogonType>
    <RunLevel>LeastPrivilege</RunLevel>
  </Principal></Principals>
  <Settings>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <ExecutionTimeLimit>PT0S</ExecutionTimeLimit>
  </Settings>
  <Actions Context="Author"><Exec>
    <Command>%SystemRoot%\\System32\\conhost.exe</Command>
    <Arguments>{arguments}</Arguments>
  </Exec></Actions>
</Task>
"""


def _task_xml(cmd: list[str]) -> str:
    """A task for this user's own logon. `schtasks /SC ONLOGON` means anyone's logon, which
    only an administrator may set up; it also stops the server on battery and after 3 days.

    `conhost --headless` because the server would otherwise sit in a terminal window, and
    closing that window ends it."""
    user = f"{os.environ.get('USERDOMAIN', '.')}\\{os.environ.get('USERNAME', '')}"
    return _TASK_XML.format(user=escape(user), arguments=escape(_quote_cmd(["--headless", *cmd])))


def cmd_mcp_install_startup(args: argparse.Namespace) -> int:
    """Install a Windows Task Scheduler task to start the MCP server at login."""
    if os.name != "nt":
        print("foreman mcp-install-startup: only supported on Windows", file=sys.stderr)
        return 1

    cfg = config.load()
    port = args.port or cfg.mcp_port
    host = args.bind

    task_name = _make_task_name()
    cmd_list = _build_mcp_serve_cmd(port, host)

    # Check if task already exists
    check_cmd = ["schtasks", "/Query", "/TN", task_name]
    done = _schtasks(check_cmd)
    if done.returncode == 0:
        print(f"foreman mcp-install-startup: task '{task_name}' already exists", file=sys.stderr)
        print(
            "  Tasks made by 0.4.1 or older run with administrator rights. To replace one, run "
            "`foreman mcp-serve uninstall-startup` in an administrator terminal, "
            "then install again.",
            file=sys.stderr,
        )
        return 0

    # Create the task
    with tempfile.TemporaryDirectory() as tmp:
        xml = Path(tmp) / "task.xml"
        xml.write_text(_task_xml(cmd_list), encoding="utf-16")
        create_cmd = ["schtasks", "/Create", "/TN", task_name, "/XML", str(xml), "/F"]
        done = _schtasks(create_cmd)
    if done.returncode != 0:
        print(
            f"foreman mcp-install-startup: failed to create task: {done.stderr}",
            file=sys.stderr,
        )
        return 1

    print(
        f"foreman mcp-install-startup: created task '{task_name}' to run at logon", file=sys.stderr
    )
    print(f"  Command: {_quote_cmd(cmd_list)}", file=sys.stderr)
    return 0


def cmd_mcp_uninstall_startup(args: argparse.Namespace) -> int:
    """Remove the Windows Task Scheduler task for the MCP server."""
    if os.name != "nt":
        print("foreman mcp-uninstall-startup: only supported on Windows", file=sys.stderr)
        return 1

    task_name = _make_task_name()

    done = _schtasks(["schtasks", "/Delete", "/TN", task_name, "/F"])
    if done.returncode != 0:
        print(f"foreman mcp-uninstall-startup: {done.stderr.strip()}", file=sys.stderr)
        return 1

    print(f"foreman mcp-uninstall-startup: removed task '{task_name}'", file=sys.stderr)
    print("  A server that is running now keeps running until you sign out.", file=sys.stderr)
    return 0


def add_mcp_serve_parser(subparsers: argparse._SubParsersAction) -> None:
    """Add the mcp-serve subcommand and its subcommands to the CLI."""
    mcp_serve = subparsers.add_parser(
        "mcp-serve", help="Run the shared MCP HTTP server (one per machine)"
    )
    mcp_serve.add_argument("--port", type=int, help="Port to bind (default: config mcp_port)")
    mcp_serve.add_argument("--bind", default="127.0.0.1", help="Bind address (default: 127.0.0.1)")
    mcp_serve.add_argument("--home", help="use this folder instead of $FOREMAN_HOME")
    mcp_serve.set_defaults(fn=cmd_mcp_serve)

    # Subcommands for startup management
    mcp_sub = mcp_serve.add_subparsers(dest="mcp_serve_cmd", help="MCP server management")

    install = mcp_sub.add_parser(
        "install-startup", help="Install Windows Task Scheduler task to run at logon"
    )
    # No defaults here: they would replace what was given before the subcommand.
    keep = argparse.SUPPRESS
    install.add_argument("--port", type=int, default=keep, help="Port to bind")
    install.add_argument("--bind", default=keep, help="Bind address (default: 127.0.0.1)")
    install.set_defaults(fn=cmd_mcp_install_startup)

    uninstall = mcp_sub.add_parser("uninstall-startup", help="Remove Windows Task Scheduler task")
    uninstall.set_defaults(fn=cmd_mcp_uninstall_startup)
