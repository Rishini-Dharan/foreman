"""Shared operations used by the CLI, the MCP server and the dashboard."""

from __future__ import annotations

import json

from . import agent, policy as pol
from .events import Tool
from .gateway import Gateway
from .mcp_server import MCP_TOOL_AGENT, tool_body
from .runtime import Runtime
from .store import Store


def resume_run(rid: str, tools: list[Tool], gateway: Gateway, store: Store,
               policy: pol.Policy, approve=None) -> agent.AgentResult:
    """Resume a run whatever started it (an `ask` agent run or an MCP tool call)."""
    rt = Runtime(store.db)
    info = rt.get(rid)
    if info.agent == MCP_TOOL_AGENT:
        spec = json.loads(info.input)
        tool = next((t for t in tools if t.name == spec["tool"]), None)
        if tool is None:
            raise LookupError(f"tool {spec['tool']} is not available now")
        rt.execute(rid, tool_body(tool, spec["args"], policy))
        return agent._result(rt, rid)
    return agent.resume(rid, tools, gateway, store, approve, policy=policy)
