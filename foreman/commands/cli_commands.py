"""Command implementations (domain-split).

This module is a compatibility shim; prefer importing from the domain modules:
- foreman.commands.run
- foreman.commands.serve
- foreman.commands.ops
- foreman.commands.common
"""

from .common import (  # noqa: F401
    _OPEN,
    _ask_approval,
    _auto_approve_allowed,
    _copy_to_clipboard,
    _make_mcp_extra_tools,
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
from .mcp_serve import (  # noqa: F401
    cmd_mcp_install_startup,
    cmd_mcp_serve,
    cmd_mcp_uninstall_startup,
)
from .ops import (  # noqa: F401
    cmd_connectors,
    cmd_eval,
    cmd_memory,
    cmd_prune,
    cmd_standup,
    cmd_stats,
    cmd_token,
    cmd_watch,
)
from .run import (  # noqa: F401
    cmd_approvals,
    cmd_ask,
    cmd_confirm,
    cmd_decide,
    cmd_do,
    cmd_queue,
    cmd_resume,
    cmd_runs,
    cmd_show,
    cmd_worker,
)
from .serve import cmd_demo, cmd_mcp, cmd_proxy, cmd_serve  # noqa: F401

__all__ = [
    "_OPEN",
    "_ask_approval",
    "_auto_approve_allowed",
    "_copy_to_clipboard",
    "_memory",
    "_policy",
    "_print_plan",
    "_print_result",
    "_setup",
    "_standup_text",
    "_start_dashboard",
    "_tools",
    "_yes_refused",
    "cmd_approvals",
    "cmd_ask",
    "cmd_confirm",
    "cmd_connectors",
    "cmd_decide",
    "cmd_demo",
    "cmd_do",
    "cmd_eval",
    "cmd_mcp",
    "cmd_memory",
    "cmd_proxy",
    "cmd_prune",
    "cmd_queue",
    "cmd_resume",
    "cmd_runs",
    "cmd_serve",
    "cmd_show",
    "cmd_standup",
    "cmd_stats",
    "cmd_token",
    "cmd_watch",
    "cmd_worker",
    "cmd_mcp_serve",
    "cmd_mcp_install_startup",
    "cmd_mcp_uninstall_startup",
    "_make_mcp_extra_tools",
]
