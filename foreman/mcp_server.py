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
import secrets
import sqlite3
import sys
import threading
import uuid
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager, nullcontext
from email.message import Message
from functools import cached_property
from http.server import ThreadingHTTPServer
from typing import IO, Any
from urllib.parse import urlparse

from . import __version__, web
from . import auth as auth_mod
from . import policy as pol
from .errors import NotFound
from .events import Tool
from .runtime import DONE, FAILED, WAITING, Context, Runtime
from .web import GuardedHandler, allowed_hosts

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

    def body(ctx: Context) -> str:
        owner = ctx.rt.owner(ctx.rid)
        decision = policy.for_owner(owner).decide(tool, args)
        outcome = ctx.authorize(tool.name, args, decision, tool.writes)
        if outcome == pol.DENY:
            raise PermissionError(f"{tool.name} is denied by Foreman policy")
        if outcome == pol.ASK:
            return "user declined this action"
        return ctx.step(
            "tool", tool.name, args, lambda: tool.call(args, owner), side_effect=tool.writes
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


def header_mismatch(headers: Message, msg: dict) -> str | None:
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
        tools: list[Tool] | Callable[[], list[Tool]],
        runtime: Runtime,
        policy: pol.Policy,
        extra: dict[str, tuple[dict, Callable[..., str]]] | None = None,
    ) -> None:
        self._make_tools = tools
        self.rt, self.policy = runtime, policy
        # name -> (tool descriptor, handler) for agent-level tools. With any of them the
        # server also offers foreman_run_result; a server of plain tools stays plain.
        self.extra = extra or {}
        # HTTP only: opens a Server on its own DB connection for one request, so requests
        # run in parallel. None = every request shares this one and they take turns.
        self.open_call: Callable[[], AbstractContextManager[Server]] | None = None

    @cached_property
    def tools(self) -> dict[str, Tool]:
        """Given as a function they are built at the first use, which `ping` never is."""
        tools = self._make_tools() if callable(self._make_tools) else self._make_tools
        return {t.name: t for t in tools}

    # --- protocol --------------------------------------------------------------------
    def handle(self, msg: dict, owner: str | None = None) -> dict | None:
        mid, method = msg.get("id"), msg.get("method", "")
        if mid is None:  # notification: never answered
            return None
        try:
            params = msg.get("params") or {}
            if modern_version(msg) is None:
                answer = self._dispatch(method, params, owner)
            else:
                answer = self._dispatch_modern(method, params, owner)
            return {"jsonrpc": "2.0", "id": mid, "result": answer}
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
            answer = {
                "supportedVersions": [MODERN_VERSION, *PROTOCOL_VERSIONS],
                "capabilities": CAPABILITIES,
                "instructions": INSTRUCTIONS,
                **_CACHE,
            }
        elif method == "tools/list":
            answer = {"tools": self.list_tools(owner), **_CACHE}
        elif method == "tools/call":
            answer = self._dispatch(method, params, owner)
        else:
            raise _RpcError(-32601, f"method not found: {method}")
        return {"resultType": "complete", **answer, "_meta": {_META + "serverInfo": SERVER_INFO}}

    def _dispatch(self, method: str, params: dict, owner: str | None = None) -> dict:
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
            return {"tools": self.list_tools(owner)}
        if method == "tools/call":
            return self.call(params.get("name", ""), params.get("arguments") or {}, owner)
        raise _RpcError(-32601, f"method not found: {method}")

    # --- tools -----------------------------------------------------------------------
    def list_tools(self, owner: str | None = None) -> list[dict]:
        out = []
        rules = self.policy.for_owner(owner)
        for t in self.tools.values():
            decision = rules.decide(t)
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
        # These have no approval step, so `ask` cannot be honoured: only `allow` offers them.
        out += [desc for name, (desc, _) in self.extra.items() if rules.limit(name) == pol.ALLOW]
        if self.extra:
            out.append(RUN_RESULT)
        return out

    def call(self, name: str, args: dict, owner: str | None = None) -> dict:
        if not isinstance(args, dict):
            raise _RpcError(-32602, "arguments must be an object")
        if name in self.extra:
            if self.policy.for_owner(owner).limit(name) != pol.ALLOW:
                return _text(f"{name} is denied by Foreman policy", error=True)
            handler = self.extra[name][1]
            who = {"owner": owner} if _takes_owner(handler) else {}
            try:
                return _text(handler(args, **who))
            except ValueError as e:  # how these tools say that an argument is wrong
                raise _RpcError(-32602, str(e)) from e
        if self.extra and name == RUN_RESULT["name"]:
            return self._run_result(str(args.get("run_id", "")), owner)
        tool = self.tools.get(name)
        if tool is None:
            raise _RpcError(-32602, f"unknown tool: {name}")
        rid = self.rt.create(MCP_TOOL_AGENT, json.dumps({"tool": name, "args": args}), owner=owner)
        run_info = self.rt.execute(rid, tool_body(tool, args, self.policy))
        if run_info.status == DONE:
            return _text(run_info.output or "")
        if run_info.status == WAITING:
            pending = self.rt.pending_for(rid)
            if pending is None:  # decided between the two lines above
                after = "; get its outcome from foreman_run_result." if self.extra else "."
                return _text(
                    f"Run {rid} was waiting for an approval that has just been decided. "
                    f"Do not retry this call{after}"
                )
            return _text(
                f"Pending approval #{pending[0]} (run {rid}). The user must approve it in "
                f"Foreman: `foreman approve {pending[0]} --resume` or the dashboard. "
                f"Do not retry this call"
                + ("; get its outcome from foreman_run_result." if self.extra else ".")
            )
        return _text(f"{run_info.status}: {run_info.error}", error=True)

    def _run_result(self, rid: str, owner: str | None) -> dict:
        try:
            run_info = self.rt.get(rid)
        except NotFound:
            return _text("no such run", error=True)
        if owner is not None and self.rt.owner(rid) != owner:
            return _text("no such run", error=True)  # do not reveal that it exists
        if run_info.status == DONE:
            return _text(f"done: {run_info.output or ''}")
        if run_info.status == WAITING:
            if pending := self.rt.pending_for(rid.split(".")[0]):
                return _text(f"{WAITING}: approval #{pending[0]} ({pending[1]}) is pending")
            return _text(
                f"{WAITING}: the user has decided, but the run was not continued yet. "
                f"The user can run `foreman resume {rid}`."
            )
        return _text(
            f"{run_info.status}: {run_info.error or 'no result yet'}", run_info.status == FAILED
        )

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
    auth: auth_mod.AuthStore | None = None,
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

    class _HTTPServer(web.LocalServer):
        def __init__(self, *args: Any) -> None:
            super().__init__(*args)
            self._loop = threading.Lock()

        def handle_error(
            self, request: Any, client_address: Any
        ) -> None:  # SSE clients disconnecting is normal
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

    if foreground:
        # Foreground mode: run in current thread, handle shutdown gracefully
        def _serve(use_shutdown_event: bool = False) -> None:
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
            def _runner() -> None:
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


class McpHandler(GuardedHandler):
    """One request to /mcp or /healthz. `_make_handler` binds it to a Server."""

    server_version = "foreman-mcp"
    mcp: Server
    db_lock: threading.Lock
    token: str | None
    auth: Any
    sessions: set[str]
    sessions_lock: threading.Lock
    slots: threading.BoundedSemaphore  # running tool calls
    streams: threading.BoundedSemaphore  # open GET streams
    _stop: threading.Event

    # --- guards ------------------------------------------------------------------
    def _origin_ok(self) -> bool:
        origin = self.headers.get("Origin")
        if not origin:
            return True  # non-browser clients send no Origin
        name = urlparse(origin).hostname or ""
        return name in {"127.0.0.1", "localhost", "::1"} | {
            host.split(":")[0] for host in allowed_hosts()
        }

    def _owner(self) -> tuple[bool, str | None]:
        """(allowed, owner sub). Shared bearer token -> local (no owner);
        an `fm_...` API token -> that user; loopback with no token -> anonymous."""
        given = self.headers.get("Authorization") or ""
        value = given[7:] if given.startswith("Bearer ") else ""
        shared = self.token
        if value and shared and secrets.compare_digest(value.encode(), shared.encode()):
            return True, None
        if value and self.auth:
            # With `open_call` no tool uses the connection the token is checked on.
            with nullcontext() if self.mcp.open_call else self.db_lock:
                record = self.auth.token_lookup(value)
            if record and auth_mod.RUN in record["scopes"]:
                return True, record["sub"]
        # Without a shared token everyone may call, except with a token that is wrong: whoever
        # sent it expects its limits and its owner to count.
        return not shared and not value, None

    def _admitted(self) -> tuple[bool, str | None]:
        """(allowed, owner); a refused request has been answered."""
        allowed, owner = False, None
        if self._host_ok() and self._origin_ok():
            try:
                allowed, owner = self._owner()
            except sqlite3.Error as e:  # the token may be fine, so this is no 403
                sys.stderr.write(f"[foreman] cannot check a token: {e}\n")
                self._send(503, b'{"error":"database busy or unavailable, try again"}')
                return False, None
        if not allowed:
            self._drain()
            self._send(403, b'{"error":"forbidden"}')
        return allowed, owner

    @contextmanager
    def _server_for(self, msgs: list) -> Iterator[Server]:
        """The Server that answers this request, on its own connection when possible."""
        if self.mcp.open_call is None:
            with self.db_lock:
                yield self.mcp
            return
        runs_tools = any(isinstance(m, dict) and m.get("method") == "tools/call" for m in msgs)
        with self.slots if runs_tools else nullcontext(), self.mcp.open_call() as own:
            yield own

    # --- plumbing ------------------------------------------------------------------
    def _send(
        self,
        code: int,
        body: bytes = b"",
        ctype: str = "application/json",
        headers: dict | None = None,
    ) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if body:
            self.wfile.write(body)

    def _rpc_error(self, code: int, message: str, http: int, mid: Any = None) -> None:
        body = json.dumps(
            {"jsonrpc": "2.0", "id": mid, "error": {"code": code, "message": message}}
        ).encode()
        self._send(http, body)

    def _session_id(self) -> str | None:
        return self.headers.get("Mcp-Session-Id")

    def _check_session(self) -> bool:
        """True if acceptable. Unknown presented ids get 404 (session expired)."""
        sid = self._session_id()
        if sid is None or sid in self.sessions:
            return True
        self._rpc_error(-32001, "session not found or expired", 404)
        return False

    # --- verbs ---------------------------------------------------------------------
    def do_GET(self) -> None:
        path = urlparse(self.path).path
        if path not in ("/healthz", "/mcp"):
            return self._send(404, b'{"error":"not found"}')
        # Same guards for both: a token-protected server must not answer health probes to
        # unauthenticated callers, or any process on the port looks "ours".
        if not self._admitted()[0]:
            return
        if path == "/healthz":
            return self._send(200, b'{"status":"ok"}')
        if "text/event-stream" not in (self.headers.get("Accept") or ""):
            return self._rpc_error(
                -32601, "method not allowed: GET stream requires Accept: text/event-stream", 405
            )
        if not self._check_session():
            return
        if not self.streams.acquire(blocking=False):
            return self._rpc_error(-32603, "too many open streams", 503)
        try:
            self._keep_alive()
        finally:
            self.streams.release()

    def _keep_alive(self) -> None:
        """Server->client stream. Foreman sends no unsolicited messages today, so this is a
        keep-alive channel (resumability hooks ride on the same socket)."""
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
                if self._stop.wait(1.0):
                    break
        except OSError:
            pass  # client went away; nothing to clean up

    def do_POST(self) -> None:
        if urlparse(self.path).path != "/mcp":
            self._drain()
            return self._send(404, b'{"error":"not found"}')
        allowed, owner = self._admitted()
        if not allowed:
            return
        accept = self.headers.get("Accept")
        if (
            accept is not None
            and "application/json" not in accept
            and "text/event-stream" not in accept
        ):
            self._drain()
            return self._rpc_error(
                -32600,
                "not acceptable: Accept must include application/json or text/event-stream",
                406,
            )
        try:
            raw = self._read_body()
            if raw is None:
                return self._rpc_error(-32600, "request entity too large", 413)
            msg = json.loads(raw.decode("utf-8"))
        except ValueError:  # bad length, bad UTF-8 or bad JSON
            if not self._check_session():
                return
            return self._rpc_error(-32700, "parse error", 400)
        self._reply(msg, owner)

    def _read_body(self) -> bytes | None:
        """The request body; None when it is too large."""
        n = int(self.headers.get("Content-Length") or 0)
        if n <= _MAX_BODY:
            return self.rfile.read(n) if n > 0 else b""
        # Drain a bounded amount so the client can finish sending before we close the
        # socket; otherwise Linux may deliver a TCP RST while the client is still mid-write
        # (BrokenPipeError / ResourceWarning).
        remaining = min(n, _MAX_BODY * 2)
        while remaining > 0:
            chunk = self.rfile.read(min(remaining, 64 * 1024))
            if not chunk:
                break
            remaining -= len(chunk)
        return None

    def _reply(self, msg: Any, owner: str | None) -> None:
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
        try:
            with self._server_for(msgs) as srv:
                done = [(m, srv.handle(m, owner)) for m in msgs if isinstance(m, dict)]
        except Exception as e:  # noqa: BLE001 - e.g. the database is down: say so
            return self._rpc_error(-32603, f"{type(e).__name__}: {e}", 500)
        headers: dict = {}
        for m, answer in done:
            if m.get("method") == "initialize" and answer is not None and "result" in answer:
                headers["Mcp-Session-Id"] = self._new_session()
        answers = [answer for _, answer in done if answer is not None]
        if not answers:  # notifications only
            return self._send(202)
        out = answers if isinstance(msg, list) else answers[0]
        if modern and "error" in answers[0]:
            status = _MODERN_STATUS.get(answers[0]["error"]["code"], 200)
            return self._send(status, json.dumps(out).encode())
        self._send(200, json.dumps(out).encode(), headers=headers)

    def _new_session(self) -> str:
        sid = uuid.uuid4().hex
        with self.sessions_lock:
            if len(self.sessions) >= _MAX_SESSIONS:
                self.sessions.pop()  # evict an arbitrary session
            self.sessions.add(sid)
        return sid

    def do_DELETE(self) -> None:
        if urlparse(self.path).path != "/mcp":
            self._drain()
            return self._send(404, b'{"error":"not found"}')
        if not self._admitted()[0]:
            return
        self.sessions.discard(self._session_id() or "")
        self._send(204)


def _make_handler(
    server: Server,
    db_lock: threading.Lock,
    sessions: set[str],
    token: str | None,
    auth: auth_mod.AuthStore | None = None,
) -> type[McpHandler]:
    bound = {
        "mcp": server,
        "db_lock": db_lock,
        "token": token,
        "auth": auth,
        "sessions": sessions,
        "sessions_lock": threading.Lock(),
        "slots": threading.BoundedSemaphore(MAX_PARALLEL_CALLS),
        "streams": threading.BoundedSemaphore(web.MAX_STREAMS),
        "_stop": threading.Event(),
    }
    return type("Handler", (McpHandler,), bound)


class _RpcError(Exception):
    def __init__(self, code: int, message: str, data: dict | None = None) -> None:
        super().__init__(message)
        self.code, self.data = code, data


def _text(s: str, error: bool = False) -> dict:
    return {"content": [{"type": "text", "text": s}], "isError": error}
