"""MCP server (stdio, JSON-RPC 2.0, newline-delimited). Stdlib only.

Exposes every live connector tool plus Foreman's own agent tools to any MCP client
(Claude Code, Cursor, OpenCode). Foreman's policy still applies:
  allow -> runs now (journaled as a run, so it shows in `foreman runs` / the dashboard)
  ask   -> becomes a durable run waiting for approval; the client is told the approval id
  deny  -> returned as a tool error

Add to Claude Code:   claude mcp add foreman -- foreman mcp
"""

from __future__ import annotations

import base64
import binascii
import inspect
import json
import os
import secrets
import sys
import threading
import uuid
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager, nullcontext
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import IO, Any
from urllib.parse import urlparse

from . import __version__
from . import auth as auth_mod
from . import policy as pol
from .errors import NotFound
from .events import Tool
from .runtime import DONE, FAILED, WAITING, Runtime

# Older clients open with an `initialize` handshake and may use an HTTP session. From
# MODERN_VERSION on there is neither: each request carries its version in `_meta`.
PROTOCOL_VERSIONS = ("2025-06-18", "2025-03-26", "2024-11-05")
MODERN_VERSION = "2026-07-28"
_META = "io.modelcontextprotocol/"
SERVER_INFO = {"name": "foreman", "version": __version__}
CAPABILITIES = {"tools": {"listChanged": False}}
INSTRUCTIONS = (
    "Foreman: tools over the user's git, GitHub, Jira, notes "
    "and a browser. Writes may return 'pending approval'."
)
# policy.toml and memory can change what is listed, so clients should ask again soon.
_CACHE = {"ttlMs": 60_000, "cacheScope": "private"}
# JSON-RPC error -> HTTP status, for modern requests; every other reply is a 200
_MODERN_STATUS = {-32020: 400, -32022: 400, -32602: 400, -32601: 404}
MCP_TOOL_AGENT = "mcp_tool"
RUN_RESULT = {
    "name": "foreman_run_result",
    "description": "Status and result of a Foreman run, e.g. a write that was waiting for "
    "the user's approval. Use the run id from the 'Pending approval' reply.",
    "inputSchema": {
        "type": "object",
        "properties": {"run_id": {"type": "string"}},
        "required": ["run_id"],
    },
    "annotations": {"readOnlyHint": True},
}

_MAX_BODY = 1024 * 1024  # cap JSON-RPC request bodies (1 MB)
_MAX_SESSIONS = 1024  # cap concurrent MCP HTTP sessions
MAX_PARALLEL_CALLS = 8  # HTTP requests running tools at once; more wait for a slot


def tool_body(tool: Tool, args: dict, policy: pol.Policy) -> Callable:
    """Journaled body for one MCP tool call; also used by `foreman resume`."""

    def body(ctx) -> str:
        outcome = ctx.authorize(tool.name, args, policy.decide(tool, args), tool.writes)
        if outcome == pol.DENY:
            raise PermissionError(f"{tool.name} is denied by Foreman policy")
        if outcome == pol.ASK:
            return "user declined this action"
        return ctx.step(
            "tool", tool.name, args, lambda: str(tool.fn(**args)), side_effect=tool.writes
        )

    return body


def rpc_line(handle: Callable[[dict], dict | None], line: str) -> str | None:
    """Answer one stdio line: a request, a notification or a batch. None = no reply.

    `handle` is only ever given objects, so valid JSON of the wrong shape gets an error
    reply instead of taking the server down."""

    def one(msg: Any) -> dict | None:
        if isinstance(msg, dict):
            return handle(msg)
        return _line_error(-32600, "invalid request: expected an object")

    try:
        msg = json.loads(line)
    except json.JSONDecodeError:
        return json.dumps(_line_error(-32700, "parse error"))
    if isinstance(msg, list) and msg:
        replies = [r for r in map(one, msg) if r is not None]
        return json.dumps(replies) if replies else None
    reply = one(msg)
    return json.dumps(reply) if reply is not None else None


def _line_error(code: int, message: str) -> dict:
    return {"jsonrpc": "2.0", "id": None, "error": {"code": code, "message": message}}


def modern_version(msg: Any) -> Any:
    """The protocol version a request names in `_meta`; None for an older-style message."""
    params = msg.get("params") if isinstance(msg, dict) else None
    meta = params.get("_meta") if isinstance(params, dict) else None
    return meta.get(_META + "protocolVersion") if isinstance(meta, dict) else None


def header_mismatch(headers, msg: dict) -> str | None:
    """Why a modern request's HTTP headers contradict its body, or None if they agree.

    Gateways route and filter on the headers while Foreman acts on the body."""
    want = {"MCP-Protocol-Version": modern_version(msg), "Mcp-Method": msg.get("method")}
    if msg.get("method") == "tools/call":
        params = msg.get("params")
        want["Mcp-Name"] = params.get("name") if isinstance(params, dict) else None
    for name, value in want.items():
        given = headers.get(name)
        if name == "Mcp-Name" and given and given.startswith("=?base64?") and given.endswith("?="):
            try:
                given = base64.b64decode(given[9:-2], validate=True).decode("utf-8")
            except (binascii.Error, UnicodeDecodeError):
                return f"Header mismatch: {name} is not valid base64"
        if given is None or given != value:
            return f"Header mismatch: {name} header does not match the request body"
    return None


def _takes_owner(handler: Callable) -> bool:
    params = inspect.signature(handler).parameters.values()
    return any(p.name == "owner" or p.kind is p.VAR_KEYWORD for p in params)


class Server:
    def __init__(
        self,
        tools: list[Tool],
        runtime: Runtime,
        policy: pol.Policy,
        extra: dict[str, tuple[dict, Callable[..., str]]] | None = None,
    ):
        self.tools = {t.name: t for t in tools}
        self.rt, self.policy = runtime, policy
        # name -> (tool descriptor, handler) for agent-level tools. With any of them the
        # server also offers foreman_run_result; a server of plain tools stays plain.
        self.extra = extra or {}
        # HTTP only: opens a Server on its own DB connection for one request, so requests
        # run in parallel. None = every request shares this one and they take turns.
        self.open_call: Callable[[], AbstractContextManager[Server]] | None = None

    # --- protocol --------------------------------------------------------------------
    def handle(self, msg: dict, owner: str | None = None) -> dict | None:
        mid, method = msg.get("id"), msg.get("method", "")
        if mid is None:  # notification: never answered
            return None
        try:
            params = msg.get("params") or {}
            if modern_version(msg) is None:
                result = self._dispatch(method, params, owner)
            else:
                result = self._dispatch_modern(method, params, owner)
            return {"jsonrpc": "2.0", "id": mid, "result": result}
        except _RpcError as e:
            error = {"code": e.code, "message": str(e), **({"data": e.data} if e.data else {})}
            return {"jsonrpc": "2.0", "id": mid, "error": error}
        except Exception as e:  # noqa: BLE001 - never crash the server on one request
            return {
                "jsonrpc": "2.0",
                "id": mid,
                "error": {"code": -32603, "message": f"{type(e).__name__}: {e}"},
            }

    def _dispatch_modern(self, method: str, params: dict, owner: str | None) -> dict:
        meta = params["_meta"]
        version = meta[_META + "protocolVersion"]
        if version != MODERN_VERSION:
            raise _RpcError(
                -32022,
                "Unsupported protocol version",
                {"supported": [MODERN_VERSION, *PROTOCOL_VERSIONS], "requested": version},
            )
        if not isinstance(meta.get(_META + "clientCapabilities"), dict):
            raise _RpcError(-32602, f"_meta needs {_META}clientCapabilities")
        if method == "server/discover":
            result = {
                "supportedVersions": [MODERN_VERSION, *PROTOCOL_VERSIONS],
                "capabilities": CAPABILITIES,
                "instructions": INSTRUCTIONS,
                **_CACHE,
            }
        elif method == "tools/list":
            result = {"tools": self.list_tools(), **_CACHE}
        elif method == "tools/call":
            result = self._dispatch(method, params, owner)
        else:
            raise _RpcError(-32601, f"method not found: {method}")
        return {"resultType": "complete", **result, "_meta": {_META + "serverInfo": SERVER_INFO}}

    def _dispatch(self, method: str, params: dict, owner: str | None = None):
        if method == "initialize":
            asked = params.get("protocolVersion", PROTOCOL_VERSIONS[0])
            return {
                "protocolVersion": asked if asked in PROTOCOL_VERSIONS else PROTOCOL_VERSIONS[0],
                "capabilities": CAPABILITIES,
                "serverInfo": SERVER_INFO,
                "instructions": INSTRUCTIONS,
            }
        if method == "ping":
            return {}
        if method == "tools/list":
            return {"tools": self.list_tools()}
        if method == "tools/call":
            return self.call(params.get("name", ""), params.get("arguments") or {}, owner)
        raise _RpcError(-32601, f"method not found: {method}")

    # --- tools -----------------------------------------------------------------------
    def list_tools(self) -> list[dict]:
        out = []
        for t in self.tools.values():
            decision = self.policy.decide(t)
            if decision == pol.DENY:
                continue  # don't advertise what can never run
            out.append(
                {
                    "name": t.name,
                    "description": t.description
                    + (" (requires approval in Foreman)" if decision == pol.ASK else ""),
                    "inputSchema": t.parameters or {"type": "object"},
                    "annotations": {
                        "readOnlyHint": not t.writes,
                        "destructiveHint": t.writes,
                        "openWorldHint": True,
                    },
                }
            )
        out += [desc for desc, _ in self.extra.values()]
        if self.extra:
            out.append(RUN_RESULT)
        return out

    def call(self, name: str, args: dict, owner: str | None = None) -> dict:
        if name in self.extra:
            handler = self.extra[name][1]
            if _takes_owner(handler):
                return _text(handler(args, owner=owner))
            return _text(handler(args))
        if self.extra and name == RUN_RESULT["name"]:
            return self._run_result(str(args.get("run_id", "")), owner)
        tool = self.tools.get(name)
        if tool is None:
            raise _RpcError(-32602, f"unknown tool: {name}")
        rid = self.rt.create(MCP_TOOL_AGENT, json.dumps({"tool": name, "args": args}), owner=owner)
        info = self.rt.execute(rid, tool_body(tool, args, self.policy))
        if info.status == DONE:
            return _text(info.output or "")
        if info.status == WAITING:
            aid = next(a[0] for a in self.rt.pending_approvals() if a[1] == rid)
            return _text(
                f"Pending approval #{aid} (run {rid}). The user must approve it in "
                f"Foreman: `foreman approve {aid} --resume` or the dashboard. "
                f"Do not retry this call"
                + ("; get its outcome from foreman_run_result." if self.extra else ".")
            )
        return _text(f"{info.status}: {info.error}", error=True)

    def _run_result(self, rid: str, owner: str | None) -> dict:
        try:
            info = self.rt.get(rid)
        except NotFound:
            return _text("no such run", error=True)
        if owner is not None and self.rt.owner(rid) != owner:
            return _text("no such run", error=True)  # do not reveal that it exists
        if info.status == DONE:
            return _text(f"done: {info.output or ''}")
        if info.status == WAITING:
            for aid, waiting, tool, *_ in self.rt.pending_approvals(owner):
                if waiting.split(".")[0] == rid.split(".")[0]:
                    return _text(f"{WAITING}: approval #{aid} ({tool}) is pending")
            return _text(
                f"{WAITING}: the user has decided, but the run was not continued yet. "
                f"The user can run `foreman resume {rid}`."
            )
        return _text(f"{info.status}: {info.error or 'no result yet'}", info.status == FAILED)

    # --- transport -------------------------------------------------------------------
    def serve(self, inp: IO[str] = sys.stdin, out: IO[str] = sys.stdout) -> None:
        for line in inp:
            line = line.strip()
            if not line:
                continue
            reply = rpc_line(self.handle, line)
            if reply is not None:
                out.write(reply + "\n")
                out.flush()


# --- HTTP transport (Streamable HTTP, MCP 2025-06-18 and 2026-07-28) -----------------
#
# Sessions, GET and DELETE below serve clients up to 2025-06-18. Newer ones only POST, and
# their headers must repeat the version, method and tool name from the body.
#
# One endpoint, POST /mcp, carries JSON-RPC requests and notifications. Responses are
# application/json (the spec also permits text/event-stream; Foreman has no
# server-initiated messages yet, so JSON keeps clients simple). GET /mcp opens the
# server->client SSE stream. DELETE /mcp terminates a session.
#
# Security mirrors the dashboard: Host allowlist (blocks DNS rebinding), Origin
# validation, and an optional bearer token (required when binding beyond loopback
# unless explicitly waived). A session id is issued on initialize; clients that
# send one are checked against it, clients that send none run statelessly.


def serve_http(
    server: Server,
    host: str = "127.0.0.1",
    port: int = 8766,
    token: str | None = None,
    auth=None,
    *,
    foreground: bool = False,
    shutdown_event: threading.Event | None = None,
) -> ThreadingHTTPServer:
    """Start the Streamable HTTP MCP server.

    By default runs in a background daemon thread (for `foreman mcp --http`).
    With `foreground=True`, runs in the current thread until `shutdown_event` is set
    or KeyboardInterrupt (for `foreman mcp-serve`).

    `auth` (an auth.AuthStore) additionally accepts `fm_...` API tokens; runs created
    with one are attributed to that user's `sub`.
    """
    db_lock = threading.Lock()  # without `open_call` the sqlite conn is shared
    sessions: set[str] = set()

    class _HTTPServer(ThreadingHTTPServer):
        def __init__(self, *args):
            super().__init__(*args)
            self._loop = threading.Lock()

        def handle_error(self, request, client_address):  # SSE clients disconnecting is normal
            pass

        def serve_forever(self, poll_interval: float = 0.5) -> None:
            """Run the accept loop, or wait for the one already running to stop. Two loops
            on one socket race for each connection and the loser blocks in accept()."""
            if self._loop.acquire(blocking=False):
                try:
                    super().serve_forever(poll_interval)
                finally:
                    self._loop.release()
                return
            while not self._loop.acquire(timeout=0.5):  # timed: see shutdown_event below
                pass
            self._loop.release()

    httpd = _HTTPServer((host, port), _make_handler(server, db_lock, sessions, token, auth))
    httpd.daemon_threads = True

    if foreground:
        # Foreground mode: run in current thread, handle shutdown gracefully
        def _serve(use_shutdown_event: bool = False):
            try:
                httpd.serve_forever(poll_interval=0.05)
            except KeyboardInterrupt:
                pass
            finally:
                # Only call server_close() when NOT using shutdown_event (i.e., running directly).
                # When using shutdown_event, the main thread calls httpd.shutdown() which
                # causes serve_forever() to exit; server_close() is then called by the main thread.
                if not use_shutdown_event:
                    httpd.server_close()

        if shutdown_event is not None:
            # Run in a thread so we can wait on shutdown_event
            def _runner():
                _serve(use_shutdown_event=True)
                shutdown_event.set()

            t = threading.Thread(target=_runner, daemon=False)
            t.start()
            # Wait for shutdown event or keyboard interrupt
            try:
                # Timed on purpose: Windows cannot interrupt an untimed wait, so the signal
                # handler that sets this event would never get to run.
                while not shutdown_event.wait(0.5):
                    pass
            except KeyboardInterrupt:
                pass
            finally:
                httpd.shutdown()
                # Join with timeout; if thread is stuck, we can't wait forever
                t.join(timeout=5.0)
                if t.is_alive():
                    # Thread didn't exit cleanly; httpd.shutdown() was called
                    pass
        else:
            _serve(use_shutdown_event=False)
    else:
        # Background mode (original behavior)
        threading.Thread(
            target=httpd.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
        ).start()
    return httpd


def check_port_free(host: str, port: int) -> bool:
    """Check if a TCP port is free on the given host."""
    import socket

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(1)
        try:
            s.bind((host, port))
            return True
        except OSError:
            return False


def wait_for_port(host: str, port: int, timeout: float = 10.0) -> bool:
    """Wait for a port to become available (server to start)."""
    import socket
    import time

    deadline = time.time() + timeout
    while time.time() < deadline:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.settimeout(0.5)
            try:
                s.connect((host, port))
                return True
            except (TimeoutError, ConnectionRefusedError, OSError, InterruptedError):
                time.sleep(0.1)
    return False


def _make_handler(
    server: Server, db_lock: threading.Lock, sessions: set[str], token: str | None, auth=None
):
    slots = threading.BoundedSemaphore(MAX_PARALLEL_CALLS)
    sessions_lock = threading.Lock()

    @contextmanager
    def server_for(msgs: list) -> Iterator[Server]:
        """The Server that answers this request, on its own connection when possible."""
        if server.open_call is None:
            with db_lock:
                yield server
            return
        runs_tools = any(isinstance(m, dict) and m.get("method") == "tools/call" for m in msgs)
        with slots if runs_tools else nullcontext(), server.open_call() as own:
            yield own

    class Handler(BaseHTTPRequestHandler):
        server_version = "foreman-mcp"

        def log_message(self, *a):
            pass

        # --- guards ------------------------------------------------------------------
        def _host_ok(self) -> bool:
            host = (self.headers.get("Host") or "").lower()
            extra = {
                h.strip().lower()
                for h in os.environ.get("FOREMAN_ALLOWED_HOSTS", "").split(",")
                if h.strip()
            }
            addr = self.server.server_address
            port = addr[1] if isinstance(addr, tuple) else 0
            return (
                host in {f"127.0.0.1:{port}", f"localhost:{port}", "[::1]", f"[::1]:{port}"} | extra
            )

        def _origin_ok(self) -> bool:
            origin = self.headers.get("Origin")
            if not origin:
                return True  # non-browser clients send no Origin
            name = urlparse(origin).hostname or ""
            extra = {
                h.strip().lower().split(":")[0]
                for h in os.environ.get("FOREMAN_ALLOWED_HOSTS", "").split(",")
                if h.strip()
            }
            return name in {"127.0.0.1", "localhost", "::1"} | extra

        def _owner(self) -> tuple[bool, str | None]:
            """(allowed, owner sub). Shared bearer token -> local (no owner);
            an `fm_...` API token -> that user; loopback with no token -> anonymous."""
            given = self.headers.get("Authorization") or ""
            value = given[7:] if given.startswith("Bearer ") else ""
            if value and token and secrets.compare_digest(value.encode(), token.encode()):
                return True, None
            if value and auth:
                # With `open_call` nothing else uses this connection, and AuthStore locks it.
                with nullcontext() if server.open_call else db_lock:
                    record = auth.token_lookup(value)
                if record and auth_mod.RUN in record["scopes"]:
                    return True, record["sub"]
            if not token:
                return True, None  # loopback default: no auth configured
            return False, None

        def _guards_ok(self) -> bool:
            return self._host_ok() and self._origin_ok()

        # --- plumbing ------------------------------------------------------------------
        def _send(
            self,
            code: int,
            body: bytes = b"",
            ctype: str = "application/json",
            headers: dict | None = None,
        ):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            for k, v in (headers or {}).items():
                self.send_header(k, v)
            self.end_headers()
            if body:
                self.wfile.write(body)

        def _rpc_error(self, code: int, message: str, http: int, mid=None):
            body = json.dumps(
                {"jsonrpc": "2.0", "id": mid, "error": {"code": code, "message": message}}
            ).encode()
            self._send(http, body)

        def _session_id(self) -> str | None:
            return self.headers.get("Mcp-Session-Id")

        def _check_session(self) -> bool:
            """True if acceptable. Unknown presented ids get 404 (session expired)."""
            sid = self._session_id()
            if sid is None or sid in sessions:
                return True
            self._rpc_error(-32001, "session not found or expired", 404)
            return False

        # --- verbs ---------------------------------------------------------------------
        def do_GET(self):
            path = urlparse(self.path).path
            if path == "/healthz":
                # Same guards as /mcp: a token-protected server must not answer health
                # probes to unauthenticated callers, or any process on the port looks "ours".
                if not self._guards_ok():
                    return self._send(403, b'{"error":"forbidden"}')
                allowed, _owner = self._owner()
                if not allowed:
                    return self._send(403, b'{"error":"forbidden"}')
                return self._send(200, b'{"status":"ok"}')
            if path != "/mcp":
                return self._send(404, b'{"error":"not found"}')
            if not self._guards_ok():
                return self._send(403, b'{"error":"forbidden"}')
            allowed, _owner = self._owner()
            if not allowed:
                return self._send(403, b'{"error":"forbidden"}')
            if "text/event-stream" not in (self.headers.get("Accept") or ""):
                return self._rpc_error(
                    -32601, "method not allowed: GET stream requires Accept: text/event-stream", 405
                )
            if not self._check_session():
                return
            # Server->client stream. Foreman sends no unsolicited messages today, so
            # this is a keep-alive channel (resumability hooks ride on the same socket).
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "keep-alive")
            self.end_headers()
            try:
                self.wfile.write(b": connected\n\n")
                self.wfile.flush()
                while not getattr(self.server, "_closed", False):
                    self.wfile.write(b": keep-alive\n\n")
                    self.wfile.flush()
                    stop = getattr(self, "_stop", None)
                    if stop is not None and stop.wait(1.0):
                        break
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass  # client went away; nothing to clean up

        def do_POST(self):
            if urlparse(self.path).path != "/mcp":
                return self._send(404, b'{"error":"not found"}')
            if not self._guards_ok():
                return self._send(403, b'{"error":"forbidden"}')
            allowed, owner = self._owner()
            if not allowed:
                return self._send(403, b'{"error":"forbidden"}')
            accept = self.headers.get("Accept")
            if (
                accept is not None
                and "application/json" not in accept
                and "text/event-stream" not in accept
            ):
                return self._rpc_error(
                    -32600,
                    "not acceptable: Accept must include application/json or text/event-stream",
                    406,
                )
            try:
                n = int(self.headers.get("Content-Length") or 0)
                if n > _MAX_BODY:
                    # Drain a bounded amount so the client can finish sending before we
                    # close the socket; otherwise Linux may deliver a TCP RST while the
                    # client is still mid-write (BrokenPipeError / ResourceWarning).
                    remaining = min(n, _MAX_BODY * 2)
                    while remaining > 0:
                        chunk = self.rfile.read(min(remaining, 64 * 1024))
                        if not chunk:
                            break
                        remaining -= len(chunk)
                    return self._rpc_error(-32600, "request entity too large", 413)
                raw = self.rfile.read(n) if n > 0 else b""
                msg = json.loads(raw.decode("utf-8"))
            except (ValueError, UnicodeDecodeError):
                if not self._check_session():
                    return
                return self._rpc_error(-32700, "parse error", 400)
            msgs = msg if isinstance(msg, list) else [msg]
            header = self.headers.get("MCP-Protocol-Version") or ""
            modern = header >= MODERN_VERSION or any(modern_version(m) is not None for m in msgs)
            if modern:
                if not isinstance(msg, dict):
                    return self._rpc_error(-32600, "send one request object per POST", 400)
                if msg.get("id") is not None and (why := header_mismatch(self.headers, msg)):
                    return self._rpc_error(-32020, why, 400, msg["id"])
            # After reading: closing with unread data resets the connection, and the
            # client would miss the 404 that tells it to start a new session.
            elif not self._check_session():
                return
            headers: dict = {}
            try:
                with server_for(msgs) as srv:
                    done = [(m, srv.handle(m, owner)) for m in msgs if isinstance(m, dict)]
            except Exception as e:  # noqa: BLE001 - e.g. the database is down: say so
                return self._rpc_error(-32603, f"{type(e).__name__}: {e}", 500)
            resps = [r for _, r in done if r is not None]
            for m, r in done:
                if m.get("method") == "initialize" and r is not None and "result" in r:
                    sid = uuid.uuid4().hex
                    with sessions_lock:
                        if len(sessions) >= _MAX_SESSIONS:
                            sessions.pop()  # evict an arbitrary session
                        sessions.add(sid)
                    headers["Mcp-Session-Id"] = sid
            if not resps:  # notifications only
                return self._send(202)
            out = resps if isinstance(msg, list) else resps[0]
            if modern and "error" in resps[0]:
                status = _MODERN_STATUS.get(resps[0]["error"]["code"], 200)
                return self._send(status, json.dumps(out).encode())
            self._send(200, json.dumps(out).encode(), headers=headers)

        def do_DELETE(self):
            if urlparse(self.path).path != "/mcp":
                return self._send(404, b'{"error":"not found"}')
            if not self._guards_ok():
                return self._send(403, b'{"error":"forbidden"}')
            allowed, _owner = self._owner()
            if not allowed:
                return self._send(403, b'{"error":"forbidden"}')
            sessions.discard(self._session_id() or "")
            self._send(204)

    Handler._stop = threading.Event()  # type: ignore[attr-defined]  # shared stop flag for SSE loops
    return Handler


class _RpcError(Exception):
    def __init__(self, code: int, message: str, data: dict | None = None):
        super().__init__(message)
        self.code, self.data = code, data


def _text(s: str, error: bool = False) -> dict:
    return {"content": [{"type": "text", "text": s}], "isError": error}
