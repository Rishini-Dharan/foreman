"""What the dashboard and the MCP server share as HTTP servers."""

from __future__ import annotations

import os
from http.server import BaseHTTPRequestHandler
from typing import Any

REQUEST_TIMEOUT = 30.0  # seconds a client may stay silent before it is dropped
MAX_STREAMS = 64  # event streams open at once; each one holds a thread
_LOOPBACK = ("127.0.0.1", "localhost", "[::1]")


def allowed_hosts() -> set[str]:
    """Public names of this server: $FOREMAN_ALLOWED_HOSTS, comma separated."""
    names = os.environ.get("FOREMAN_ALLOWED_HOSTS", "").split(",")
    return {name.strip().lower() for name in names if name.strip()}


class GuardedHandler(BaseHTTPRequestHandler):
    timeout = REQUEST_TIMEOUT

    def log_message(self, *args: Any) -> None:
        pass

    def _host_ok(self) -> bool:
        """The Host allowlist: a web page that points its own name at this machine (DNS
        rebinding) still sends that name."""
        address = self.server.server_address
        port = address[1] if isinstance(address, tuple) else 0
        host = (self.headers.get("Host") or "").lower()
        return host in {"[::1]", *(f"{name}:{port}" for name in _LOOPBACK)} | allowed_hosts()
