"""MCP server (stdio, JSON-RPC 2.0, newline-delimited). Stdlib only.

Exposes every live connector tool plus Foreman's own agent tools to any MCP client
(Claude Code, Cursor, OpenCode). Foreman's policy still applies:
  allow -> runs now (journaled as a run, so it shows in `foreman runs` / the dashboard)
  ask   -> becomes a durable run waiting for approval; the client is told the approval id
  deny  -> returned as a tool error

Add to Claude Code:   claude mcp add foreman -- foreman mcp
"""

from __future__ import annotations

import json
import sys
from collections.abc import Callable
from typing import IO

from . import __version__
from . import policy as pol
from .events import Tool
from .runtime import DONE, WAITING, Runtime

PROTOCOL_VERSIONS = ("2025-06-18", "2025-03-26", "2024-11-05")
MCP_TOOL_AGENT = "mcp_tool"


def tool_body(tool: Tool, args: dict, policy: pol.Policy) -> Callable:
    """Journaled body for one MCP tool call; also used by `foreman resume`."""
    def body(ctx) -> str:
        decision = policy.decide(tool)
        if decision == pol.DENY:
            raise PermissionError(f"{tool.name} is denied by Foreman policy")
        if decision == pol.ASK and not ctx.approval(tool.name, args):
            return "user declined this action"
        return ctx.step("tool", tool.name, args, lambda: str(tool.fn(**args)),
                        side_effect=tool.writes)
    return body


class Server:
    def __init__(self, tools: list[Tool], runtime: Runtime, policy: pol.Policy,
                 extra: dict[str, tuple[dict, Callable[[dict], str]]] | None = None):
        self.tools = {t.name: t for t in tools}
        self.rt, self.policy = runtime, policy
        self.extra = extra or {}   # name -> (tool descriptor, handler) for agent-level tools

    # --- protocol --------------------------------------------------------------------
    def handle(self, msg: dict) -> dict | None:
        mid, method = msg.get("id"), msg.get("method", "")
        if mid is None:                       # notification: never answered
            return None
        try:
            result = self._dispatch(method, msg.get("params") or {})
            return {"jsonrpc": "2.0", "id": mid, "result": result}
        except _RpcError as e:
            return {"jsonrpc": "2.0", "id": mid, "error": {"code": e.code, "message": str(e)}}
        except Exception as e:  # noqa: BLE001 - never crash the server on one request
            return {"jsonrpc": "2.0", "id": mid,
                    "error": {"code": -32603, "message": f"{type(e).__name__}: {e}"}}

    def _dispatch(self, method: str, params: dict):
        if method == "initialize":
            asked = params.get("protocolVersion", PROTOCOL_VERSIONS[0])
            return {"protocolVersion": asked if asked in PROTOCOL_VERSIONS else PROTOCOL_VERSIONS[0],
                    "capabilities": {"tools": {"listChanged": False}},
                    "serverInfo": {"name": "foreman", "version": __version__},
                    "instructions": "Foreman: tools over the user's git, GitHub, Jira, notes "
                                    "and a browser. Writes may return 'pending approval'."}
        if method == "ping":
            return {}
        if method == "tools/list":
            return {"tools": self.list_tools()}
        if method == "tools/call":
            return self.call(params.get("name", ""), params.get("arguments") or {})
        raise _RpcError(-32601, f"method not found: {method}")

    # --- tools -----------------------------------------------------------------------
    def list_tools(self) -> list[dict]:
        out = []
        for t in self.tools.values():
            decision = self.policy.decide(t)
            if decision == pol.DENY:
                continue                      # don't advertise what can never run
            out.append({"name": t.name, "description": t.description +
                        (" (requires approval in Foreman)" if decision == pol.ASK else ""),
                        "inputSchema": t.parameters or {"type": "object"},
                        "annotations": {"readOnlyHint": not t.writes,
                                        "destructiveHint": t.writes,
                                        "openWorldHint": True}})
        out += [desc for desc, _ in self.extra.values()]
        return out

    def call(self, name: str, args: dict) -> dict:
        if name in self.extra:
            return _text(self.extra[name][1](args))
        tool = self.tools.get(name)
        if tool is None:
            raise _RpcError(-32602, f"unknown tool: {name}")
        rid = self.rt.create(MCP_TOOL_AGENT, json.dumps({"tool": name, "args": args}))
        info = self.rt.execute(rid, tool_body(tool, args, self.policy))
        if info.status == DONE:
            return _text(info.output or "")
        if info.status == WAITING:
            aid = next(a[0] for a in self.rt.pending_approvals() if a[1] == rid)
            return _text(f"Pending approval #{aid} (run {rid}). The user must approve it in "
                         f"Foreman: `foreman approve {aid} --resume` or the dashboard. "
                         f"Do not retry this call.")
        return _text(f"{info.status}: {info.error}", error=True)

    # --- transport -------------------------------------------------------------------
    def serve(self, inp: IO[str] = sys.stdin, out: IO[str] = sys.stdout) -> None:
        for line in inp:
            line = line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except json.JSONDecodeError:
                resp = {"jsonrpc": "2.0", "id": None,
                        "error": {"code": -32700, "message": "parse error"}}
            else:
                resp = self.handle(msg)
            if resp is not None:
                out.write(json.dumps(resp) + "\n")
                out.flush()


class _RpcError(Exception):
    def __init__(self, code: int, message: str):
        super().__init__(message)
        self.code = code


def _text(s: str, error: bool = False) -> dict:
    return {"content": [{"type": "text", "text": s}], "isError": error}
