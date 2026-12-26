"""What the dashboard and the MCP server share as HTTP servers."""

from __future__ import annotations

import contextlib
import errno
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from .errors import PortInUse

REQUEST_TIMEOUT = 30.0  # seconds a client may stay silent before it is dropped
MAX_DRAIN = 64 * 1024  # bytes read from a refused request
MAX_STREAMS = 64  # event streams open at once; each one holds a thread
_LOOPBACK = ("127.0.0.1", "localhost", "[::1]")


def allowed_hosts() -> set[str]:
    """Public names of this server: $FOREMAN_ALLOWED_HOSTS, comma separated."""
    names = os.environ.get("FOREMAN_ALLOWED_HOSTS", "").split(",")
    return {name.strip().lower() for name in names if name.strip()}


class LocalServer(ThreadingHTTPServer):
    # On Unix this allows a quick restart. On Windows it lets a second server share the port,
    # and either of them may get a connection.
    allow_reuse_address = os.name != "nt"
    daemon_threads = True

    def server_bind(self) -> None:
        try:
            super().server_bind()
        except OSError as e:
            if e.errno not in (errno.EADDRINUSE, errno.EACCES):
                raise
            host, port = self.server_address[:2]
            raise PortInUse(
                f"port {port} on {host!s} is in use or not allowed; choose another with --port"
            ) from e


class GuardedHandler(BaseHTTPRequestHandler):
    timeout = REQUEST_TIMEOUT

    def log_message(self, *args: Any) -> None:
        pass

    def _drain(self) -> None:
        """Read the body of a request that is refused without looking at it. Closing the
        connection with unread data resets it, and the client may never see the answer."""
        with contextlib.suppress(ValueError):
            length = int(self.headers.get("Content-Length") or 0)
            self.rfile.read(max(0, min(length, MAX_DRAIN)))

    def _host_ok(self) -> bool:
        """The Host allowlist: a web page that points its own name at this machine (DNS
        rebinding) still sends that name."""
        address = self.server.server_address
        port = address[1] if isinstance(address, tuple) else 0
        host = (self.headers.get("Host") or "").lower()
        return host in {"[::1]", *(f"{name}:{port}" for name in _LOOPBACK)} | allowed_hosts()
