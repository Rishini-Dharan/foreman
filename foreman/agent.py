"""Tool-using agent loop with a human approval gate for side-effecting tools."""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass, field

from .events import Tool
from .gateway import Gateway
from .store import Store

SYSTEM = """You are Foreman, a personal engineering assistant with tools over the user's
git repos, GitHub, Jira, notes vault and a headless browser.
Use tools to get facts instead of guessing. Prefer read tools. Tools that write
(comments, notes) need the user's approval; if declined, say so and continue.
Be concise. Cite PR URLs / issue keys / note paths you used."""

Approver = Callable[[Tool, dict], bool]


def deny_all(tool: Tool, args: dict) -> bool:
    return False


@dataclass
class AgentResult:
    answer: str
    trace: list[dict] = field(default_factory=list)
    ok: bool = True


def run(question: str, tools: list[Tool], gateway: Gateway, store: Store,
        approve: Approver = deny_all, max_steps: int = 8) -> AgentResult:
    by_name = {t.name: t for t in tools}
    messages: list[dict] = [{"role": "system", "content": SYSTEM},
                            {"role": "user", "content": question}]
    trace: list[dict] = []
    schemas = [t.schema() for t in tools] or None

    for _ in range(max_steps):
        msg = gateway.complete(messages, tools=schemas, use_cache=False)
        calls = msg.get("tool_calls") or []
        messages.append({"role": "assistant", "content": msg.get("content") or "",
                         **({"tool_calls": calls} if calls else {})})
        if not calls:
            res = AgentResult(msg.get("content") or "", trace)
            store.log_run("ask", question, res.answer, trace, True)
            return res
        for call in calls:
            name = call["function"]["name"]
            try:
                args = json.loads(call["function"].get("arguments") or "{}")
            except json.JSONDecodeError:
                args = {}
            output = _invoke(by_name.get(name), name, args, approve)
            trace.append({"tool": name, "args": args, "output": output[:500]})
            messages.append({"role": "tool", "tool_call_id": call["id"], "content": output})

    res = AgentResult(f"Stopped after {max_steps} steps without a final answer.", trace, ok=False)
    store.log_run("ask", question, res.answer, trace, False)
    return res


def _invoke(tool: Tool | None, name: str, args: dict, approve: Approver) -> str:
    if tool is None:
        return f"error: no tool named {name}"
    if tool.writes and not approve(tool, args):
        return "user declined this action"
    try:
        return str(tool.fn(**args))
    except Exception as exc:  # noqa: BLE001 - surface tool errors to the model
        return f"error: {type(exc).__name__}: {str(exc)[:300]}"
