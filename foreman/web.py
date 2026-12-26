"""What the dashboard and the MCP server share as HTTP servers."""

from __future__ import annotations

import contextlib
import errno
import os
import socket
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from .errors import PortInUse

REQUEST_TIMEOUT = 30.0  # seconds a client may stay silent before it is dropped
MAX_DRAIN = 64 * 1024  # bytes read from a refused request
DRAIN_TIME = 2.0  # seconds a refused client has to send the rest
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
        if sys.platform == "win32":  # else 127.0.0.1 and 0.0.0.0 can share a port
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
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
    _read = 0  # bytes of the body read so far

    def log_message(self, *args: Any) -> None:
        pass

    def _drain(self) -> None:
        """Read the body of a request that is refused without looking at it. Closing the
        connection with unread data resets it, and the client may never see the answer."""
        with contextlib.suppress(ValueError, OSError):
            left = min(int(self.headers.get("Content-Length") or 0), MAX_DRAIN) - self._read
            until = time.monotonic() + DRAIN_TIME
            while left > 0 and (wait := until - time.monotonic()) > 0:
                self.connection.settimeout(wait)
                got = len(self.rfile.read1(left))
                if not got:
                    break
                left -= got
                self._read += got
        with contextlib.suppress(OSError):
            self.connection.settimeout(self.timeout)

    def _host_ok(self) -> bool:
        """The Host allowlist: a web page that points its own name at this machine (DNS
        rebinding) still sends that name."""
        address = self.server.server_address
        port = address[1] if isinstance(address, tuple) else 0
        host = (self.headers.get("Host") or "").lower()
        return host in {"[::1]", *(f"{name}:{port}" for name in _LOOPBACK)} | allowed_hosts()
