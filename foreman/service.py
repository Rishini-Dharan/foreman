"""Shared operations used by the CLI, the MCP server and the dashboard."""

from __future__ import annotations

import json

from . import agent
from . import policy as pol
from .errors import CannotResume
from .events import Tool
from .gateway import Gateway
from .mcp_server import MCP_TOOL_AGENT, tool_body
from .runtime import Runtime
from .store import Store


def resume_run(
    rid: str,
    tools: list[Tool],
    gateway: Gateway,
    store: Store,
    policy: pol.Policy,
    approve: agent.Approver | None = None,
    max_steps: int | None = None,
) -> agent.AgentResult:
    """Resume a run whatever started it (an `ask` agent run or an MCP tool call)."""
    rt = Runtime(store.db)
    run_info = rt.get(rid)
    limit = {"max_steps": max_steps} if max_steps else {}
    root = rid.split(".")[0]
    if root != rid or run_info.agent == "plan":  # multi-agent: always resume from the root
        from . import team

        team.resume(root, tools, gateway, rt, policy, approve, **limit)
        return agent._result(rt, root)
    if run_info.agent == MCP_TOOL_AGENT:
        spec = json.loads(run_info.input)
        tool = next((t for t in tools if t.name == spec["tool"]), None)
        if tool is None:
            raise CannotResume(f"tool {spec['tool']} is not available now")
        rt.execute(rid, tool_body(tool, spec["args"], policy))
        return agent._result(rt, rid)
    if run_info.agent == "mcp_proxy_tool":
        raise CannotResume(
            f"run {rid} is a proxied MCP tool call; resume it from the running "
            f"`foreman proxy` process (it owns the downstream server)"
        )
    if run_info.agent == "standup":
        from .commands.common import resume_standup

        resume_standup(rid, gateway, store)
        return agent._result(rt, rid)
    return agent.resume(rid, tools, gateway, store, approve, policy=policy, **limit)
