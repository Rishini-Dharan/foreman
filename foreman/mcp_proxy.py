"""MCP proxy: wrap any downstream stdio MCP server behind Foreman policy/approvals.

`foreman proxy -- <downstream command...>` runs this as an MCP server on stdio.
Upstream MCP clients (Claude Code, Cursor, Codex) see Foreman; Foreman forwards to
the downstream server after applying policy, argument rules, approval binding, and
output shaping.

Trust boundary: the downstream command is operator-supplied and is executed
directly (no shell) as a subprocess with this process's privileges. Only wrap
commands you trust. The resolved command is printed to stderr at startup for
the operator; it is deliberately not written to the audit log, where CLI
arguments could leak embedded secrets.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import shutil
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import IO, Any

from . import policy as pol
from .errors import CommandNotFound, DownstreamLost
from .mcp_server import _RpcError, rpc_line
from .redact import redact_secrets  # re-exported for existing callers/tests
from .runtime import (
    ATTENTION,
    DONE,
    INTERRUPTED,
    STALLED,
    WAITING,
    Context,
    RunInfo,
    Runtime,
    approval_digest,
)

_MAX_OUTPUT = 64 * 1024  # default max chars for proxied tool output

__all__ = ["ProxyServer", "StdioMCPClient", "redact_secrets", "shape_result"]


def _truncate_text(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    head = text[: max(0, limit - 80)]
    return head + f"\n\n[truncated {len(text) - len(head)} chars by foreman proxy]"


def _safe_json(obj: Any) -> str:
    try:
        return json.dumps(obj, sort_keys=True, default=str)
    except (TypeError, ValueError, RecursionError):
        return str(obj)


def shape_result(result: Any, limit: int = _MAX_OUTPUT) -> dict:
    """Bound tool result size while preserving MCP result structure where possible."""
    if not isinstance(result, dict):
        text = _truncate_text(_safe_json(result) if not isinstance(result, str) else result, limit)
        return {"content": [{"type": "text", "text": text}], "isError": False}

    raw = _safe_json(result)
    if len(raw) <= limit:
        return result

    # Oversized: deep-copy via JSON and truncate text fields inside content items.
    trimmed = json.loads(raw)
    content = trimmed.get("content")
    if isinstance(content, list) and content:
        per = max(256, limit // len(content))
        for item in content:
            if isinstance(item, dict) and isinstance(item.get("text"), str):
                item["text"] = _truncate_text(item["text"], per)
    raw2 = _safe_json(trimmed)
    if len(raw2) <= limit:
        return trimmed

    # Still too big: collapse to a single truncated text block, preserve isError.
    is_error = bool(trimmed.get("isError")) if isinstance(trimmed.get("isError"), bool) else False
    return {"content": [{"type": "text", "text": _truncate_text(raw2, limit)}], "isError": is_error}


def _is_write_tool(desc: dict) -> bool:
    ann = desc.get("annotations") or {}
    if not isinstance(ann, dict):
        return True
    if ann.get("readOnlyHint") is True:
        return False
    if ann.get("destructiveHint") is True:
        return True
    # Unknown annotations default safely to write.
    if "readOnlyHint" in ann or "destructiveHint" in ann:
        return not bool(ann.get("readOnlyHint"))
    return True


def _close_quietly(stream: IO[str]) -> None:
    with contextlib.suppress(OSError, ValueError):
        stream.close()


class StdioMCPClient:
    """Synchronous stdio JSON-RPC client for a downstream MCP server."""

    def __init__(
        self,
        command: list[str],
        *,
        response_timeout: float | None = None,
        max_line_chars: int = 4 * 1024 * 1024,
        max_line_bytes: int | None = None,
    ) -> None:
        # The downstream stream is text mode, so the cap counts characters,
        # not bytes (multibyte UTF-8 can exceed the nominal byte budget).
        # max_line_bytes is kept as a deprecated alias for existing callers.
        if max_line_bytes is not None:
            max_line_chars = max_line_bytes
        self.command = command
        self.proc: subprocess.Popen[str] | None = None
        self._lock = threading.Lock()
        self._next_id = 1
        self.response_timeout = response_timeout
        self.max_line_chars = max_line_chars

    def alive(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    @property
    def max_line_bytes(self) -> int:
        """Deprecated alias for max_line_chars (see __init__)."""
        return self.max_line_chars

    def start(self) -> None:
        program, *rest = self.command
        if os.name == "nt":  # Windows itself finds only .exe files, and npx is a .cmd
            program = shutil.which(program) or program
        try:
            self.proc = subprocess.Popen(
                [program, *rest],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=sys.stderr,
                text=True,
                encoding="utf-8",
                bufsize=1,
            )
        except OSError as e:
            raise CommandNotFound(f"cannot start {self.command[0]!r}: {e.strerror}") from e

    def close(self) -> None:
        with self._lock:
            self._close_locked()

    def _close_locked(self) -> None:
        proc = self.proc
        self.proc = None
        if proc is None:
            return
        try:
            if proc.stdin:
                proc.stdin.close()
        except OSError:
            pass
        try:
            proc.terminate()
            proc.wait(timeout=2)
        except (OSError, subprocess.TimeoutExpired):
            try:
                proc.kill()
                proc.wait(timeout=2)
            except (OSError, subprocess.TimeoutExpired):
                pass
        if proc.stdout:
            # After a timeout a reader thread still holds the stream, and close() waits for it.
            # The end of the process ends that read, unless a child of it (npx) keeps the pipe.
            closer = threading.Thread(target=_close_quietly, args=(proc.stdout,), daemon=True)
            closer.start()
            closer.join(timeout=2)

    def __enter__(self) -> StdioMCPClient:
        self.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def request(self, method: str, params: dict | None = None) -> dict:
        with self._lock:
            if self.proc is None or self.proc.stdin is None or self.proc.stdout is None:
                raise RuntimeError("downstream MCP server is not running")
            rid = self._next_id
            self._next_id += 1
            msg = {"jsonrpc": "2.0", "id": rid, "method": method, "params": params or {}}
            self.proc.stdin.write(json.dumps(msg) + "\n")
            self.proc.stdin.flush()
            deadline = (time.time() + self.response_timeout) if self.response_timeout else None
            while True:
                if deadline is not None:
                    remaining = deadline - time.time()
                    if remaining <= 0:
                        self._close_locked()
                        raise TimeoutError(
                            f"downstream MCP server timed out after {self.response_timeout}s"
                        )
                    try:
                        line = self._readline_with_timeout(self.proc.stdout, remaining)
                    except TimeoutError:
                        self._close_locked()
                        raise
                    except RuntimeError:
                        # oversized line (bounded read) -- stream state is untrustworthy
                        self._close_locked()
                        raise
                else:
                    try:
                        line = self._readline_bounded(self.proc.stdout)
                    except RuntimeError:
                        self._close_locked()
                        raise
                if line == "":
                    self._close_locked()
                    raise DownstreamLost("downstream MCP server closed stdout")
                line = line.strip()
                if not line:
                    continue
                try:
                    resp = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(resp, dict) and "method" in resp and resp.get("id") is not None:
                    self._answer(resp)
                    continue
                # ignore notifications from downstream; only return matching response
                if (
                    isinstance(resp, dict)
                    and resp.get("id") == rid
                    and ("result" in resp or "error" in resp)
                ):
                    return resp

    def _answer(self, asked: dict) -> None:
        """The server asks something back (sampling, roots). Foreman offers none of that, but
        without a reply the server waits and the call runs into its timeout."""
        reply: dict = {"jsonrpc": "2.0", "id": asked["id"]}
        if asked["method"] == "ping":
            reply["result"] = {}
        else:
            reply["error"] = {"code": -32601, "message": f"not supported: {asked['method']}"}
        assert self.proc is not None and self.proc.stdin is not None
        self.proc.stdin.write(json.dumps(reply) + "\n")
        self.proc.stdin.flush()

    def _readline_bounded(self, stream: IO[str]) -> str:
        """Read one newline-terminated line without ever buffering an oversized one.

        Each underlying ``readline(size)`` call is capped at the remaining room,
        so a downstream that floods without a newline is rejected (RuntimeError)
        after at most ``max_line_chars`` (+1 to detect overflow) chars, instead
        of after allocating the whole line. Returns "" at EOF, or a final line
        without a trailing newline at EOF.
        """
        parts: list[str] = []
        total = 0
        while True:
            room = self.max_line_chars - total + 1  # +1 so overflow is detectable
            if room <= 0:
                raise DownstreamLost(
                    f"downstream MCP response exceeded {self.max_line_chars} chars"
                )
            piece = stream.readline(room)
            if not piece:
                return "".join(parts)
            parts.append(piece)
            total += len(piece)
            if total > self.max_line_chars:
                raise DownstreamLost(
                    f"downstream MCP response exceeded {self.max_line_chars} chars"
                )
            if piece.endswith("\n"):
                return "".join(parts)
            if len(piece) < room:
                return "".join(parts)  # EOF partial line

    def _readline_with_timeout(self, stream: IO[str], timeout: float) -> str:
        """Read one bounded line with a timeout (portable: thread + queue).

        On timeout the caller closes the downstream process/pipes; the daemon
        reader thread may linger until the pipe actually closes (best-effort on
        Windows), but it cannot delay the TimeoutError seen by the caller.
        """
        import queue as _queue

        q: _queue.Queue[str | BaseException] = _queue.Queue(maxsize=1)

        def _read() -> None:
            try:
                q.put(self._readline_bounded(stream))
            except BaseException as e:  # noqa: BLE001
                q.put(e)

        t = threading.Thread(target=_read, daemon=True)
        t.start()
        try:
            item = q.get(timeout=timeout)
        except _queue.Empty as e:
            raise TimeoutError(f"downstream MCP server timed out after {timeout:.1f}s") from e
        if isinstance(item, BaseException):
            raise item
        return item

    def notify(self, method: str, params: dict | None = None) -> None:
        with self._lock:
            if self.proc is None or self.proc.stdin is None:
                return
            msg = {"jsonrpc": "2.0", "method": method, "params": params or {}}
            self.proc.stdin.write(json.dumps(msg) + "\n")
            self.proc.stdin.flush()


class ProxyServer:
    """MCP server that proxies tool calls to a downstream stdio MCP server."""

    def __init__(
        self,
        downstream: StdioMCPClient,
        runtime: Runtime,
        policy: pol.Policy,
        output_limit: int = _MAX_OUTPUT,
        audit_path: str | os.PathLike | None = None,
    ) -> None:
        self.downstream = downstream
        self.rt = runtime
        self.policy = policy
        self.output_limit = output_limit
        self.audit_path = os.fspath(audit_path) if audit_path else None
        self._tool_cache: dict[str, dict] = {}
        # The watcher thread resumes runs on the same DB connection that serves calls; one
        # thread's commit or rollback must not land in the middle of the other's writes.
        self._run_lock = threading.RLock()
        self._start_lock = threading.Lock()
        self._init_params: dict | None = None  # the client's handshake, for a restart
        # Several proxies can share one database. Only the one that wraps the same server may
        # carry out what was approved for it.
        command = getattr(downstream, "command", None)
        self.server_id = (
            hashlib.sha256(_safe_json(command).encode()).hexdigest()[:12] if command else None
        )
        self._watch_stop = threading.Event()
        self._watch_thread: threading.Thread | None = None

    def _audit(self, **row: Any) -> None:
        """Best-effort audit sink: never fail a (possibly already-executed) tool call.

        Audit runs after the downstream side effect in the call paths, so a
        full/unwritable audit file must degrade to a stderr warning, not an
        error response that invites the client to retry a completed write.
        """
        if not self.audit_path:
            return
        try:
            rec = {"ts": time.time(), **row}
            for k, v in list(rec.items()):
                if isinstance(v, str):
                    rec[k] = redact_secrets(v)
                elif isinstance(v, (dict, list)):
                    rec[k] = json.loads(redact_secrets(_safe_json(v)))
            path = self.audit_path
            Path(path).parent.mkdir(parents=True, exist_ok=True)
            with Path(path).open("a", encoding="utf-8") as f:
                f.write(json.dumps(rec, default=str) + "\n")
        except Exception as exc:  # noqa: BLE001 - audit is non-fatal by design
            print(f"[foreman-proxy] audit write failed ({self.audit_path}): {exc}", file=sys.stderr)

    def _ensure_downstream(self) -> None:
        """Start the wrapped server again if a timeout or a crash ended it."""
        alive = getattr(self.downstream, "alive", None)
        with self._start_lock:
            if alive is None or alive():
                return
            print("[foreman-proxy] restarting the downstream server", file=sys.stderr)
            self.downstream.close()
            self.downstream.start()
            if self._init_params is not None:
                self.downstream.request("initialize", self._init_params)
                self.downstream.notify("notifications/initialized")

    def _refresh_tools(self) -> list[dict]:
        self._ensure_downstream()
        tools: list[dict] = []
        params: dict = {}
        for _ in range(100):  # pages; a server that never ends its list must not hang us
            resp = self.downstream.request("tools/list", params)
            if "error" in resp:
                err = resp["error"]
                raise _RpcError(err.get("code", -32603), err.get("message", "downstream error"))
            answer = resp.get("result") or {}
            tools += answer.get("tools") or []
            if not answer.get("nextCursor"):
                break
            params = {"cursor": answer["nextCursor"]}
        self._tool_cache = {t.get("name", ""): t for t in tools if isinstance(t, dict)}
        return tools

    def handle(self, msg: dict) -> dict | None:
        mid, method = msg.get("id"), msg.get("method", "")
        if mid is None:
            # forward notifications to downstream best-effort
            try:
                self.downstream.notify(method, msg.get("params") or {})
            except Exception as exc:  # noqa: BLE001 - report, notifications stay fire-and-forget
                print(
                    f"[foreman-proxy] downstream notification {method} failed: {exc}",
                    file=sys.stderr,
                )
            return None
        try:
            answer = self._dispatch(method, msg.get("params") or {})
            return {"jsonrpc": "2.0", "id": mid, "result": answer}
        except _RpcError as e:
            return {"jsonrpc": "2.0", "id": mid, "error": {"code": e.code, "message": str(e)}}
        except Exception as e:  # noqa: BLE001
            return {
                "jsonrpc": "2.0",
                "id": mid,
                "error": {"code": -32603, "message": f"{type(e).__name__}: {e}"},
            }

    def _dispatch(self, method: str, params: dict) -> Any:
        if method == "initialize":
            self._ensure_downstream()
            resp = self.downstream.request("initialize", params)
            if "error" in resp:
                err = resp["error"]
                raise _RpcError(err.get("code", -32603), err.get("message", "downstream error"))
            self._init_params = params
            answer = resp.get("result")
            if isinstance(answer, dict) and isinstance(answer.get("capabilities"), dict):
                # Only tools pass through the policy, so do not promise resources or prompts.
                caps = {k: v for k, v in answer["capabilities"].items() if k == "tools"}
                answer = {**answer, "capabilities": caps}
            return answer
        if method == "ping":
            return {}
        if method == "tools/list":
            tools = self._refresh_tools()
            out = []
            for t in tools:
                name = t.get("name", "")
                writes = _is_write_tool(t)
                decision = self.policy.decide_call(name, writes)
                if decision == pol.DENY:
                    continue
                desc = dict(t)
                if decision == pol.ASK:
                    d = desc.get("description") or ""
                    desc["description"] = d + " (requires approval in Foreman)"
                out.append(desc)
            return {"tools": out}
        if method == "tools/call":
            return self._call_tool(params.get("name", ""), params.get("arguments") or {})
        raise _RpcError(-32601, f"method not found: {method}")

    def _tool_desc(self, name: str) -> dict:
        desc = self._tool_cache.get(name)
        if desc is None:
            try:
                self._refresh_tools()
            except Exception as exc:  # noqa: BLE001 - fall back to safe write default, but say so
                print(f"[foreman-proxy] refresh tools for {name} failed: {exc}", file=sys.stderr)
            desc = self._tool_cache.get(name) or {}
        return desc

    def _make_body(self, name: str, args: dict, writes: bool) -> Callable[[Any], str]:
        def body(ctx: Context) -> str:
            decision = self.policy.decide_call(name, writes, args)
            outcome = ctx.authorize(name, args, decision, writes)
            if outcome == pol.DENY:
                raise PermissionError(f"{name} is denied by Foreman policy")
            if outcome == pol.ASK:
                return json.dumps(
                    {
                        "content": [{"type": "text", "text": "user declined this action"}],
                        "isError": False,
                    }
                )
            answer = ctx.step(
                "tool", name, args, lambda: self._forward_call(name, args), side_effect=writes
            )
            # ensure stored output is a JSON string
            if isinstance(answer, str):
                # could be legacy/string result; wrap as MCP text
                return json.dumps({"content": [{"type": "text", "text": answer}], "isError": False})
            return json.dumps(answer, default=str)

        return body

    def _call_tool(self, name: str, args: dict) -> dict:
        with self._run_lock:
            return self._call_tool_locked(name, args)

    def _call_tool_locked(self, name: str, args: dict) -> dict:
        if not name:
            raise _RpcError(-32602, "missing tool name")
        desc = self._tool_desc(name)
        writes = _is_write_tool(desc)
        decision = self.policy.decide_call(name, writes, args)
        digest = approval_digest(name, args)
        t0 = time.time()
        if decision == pol.DENY:
            self._audit(
                event="tool_call",
                tool=name,
                digest=digest,
                decision="deny",
                outcome="blocked",
                latency_ms=0,
            )
            raise _RpcError(-32603, f"{name} is denied by Foreman policy")

        rid = self.rt.create(
            "mcp_proxy_tool",
            json.dumps({"tool": name, "args": args, "digest": digest, "server": self.server_id}),
        )
        run_info = self.rt.execute(rid, self._make_body(name, args, writes))
        latency_ms = round((time.time() - t0) * 1000)

        if run_info.status == DONE:
            self._audit(
                event="tool_call",
                tool=name,
                digest=digest,
                decision=decision,
                outcome="ok",
                latency_ms=latency_ms,
                run_id=rid,
            )
            return self._result_from_info(run_info)
        if run_info.status == WAITING:
            pending = self.rt.pending_for(rid)
            aid = pending[0] if pending else None
            msg = (
                f"Pending approval #{aid} (run {rid}, digest {digest[:12]}). "
                f"The user must approve it in Foreman: `foreman approve {aid}` or the "
                f"dashboard; this proxy then runs it. Do not retry this call."
            )
            if aid is None:
                msg = (
                    f"Pending approval (run {rid}, digest {digest[:12]}). "
                    f"The user must approve it in Foreman. Do not retry this call."
                )
            self._audit(
                event="tool_call",
                tool=name,
                digest=digest,
                decision=decision,
                outcome="pending_approval",
                latency_ms=latency_ms,
                run_id=rid,
                approval_id=aid,
            )
            return {"content": [{"type": "text", "text": msg}], "isError": False}
        self._audit(
            event="tool_call",
            tool=name,
            digest=digest,
            decision=decision,
            outcome=run_info.status,
            latency_ms=latency_ms,
            run_id=rid,
            error=redact_secrets((run_info.error or "")[:500]),
        )
        return {
            "content": [{"type": "text", "text": f"{run_info.status}: {run_info.error}"}],
            "isError": True,
        }

    def _result_from_info(self, run_info: RunInfo) -> dict:
        out = run_info.output or ""
        if isinstance(out, dict):
            return shape_result(out, self.output_limit)
        if isinstance(out, str):
            try:
                parsed = json.loads(out)
            except (json.JSONDecodeError, TypeError, ValueError):
                return {
                    "content": [{"type": "text", "text": _truncate_text(out, self.output_limit)}],
                    "isError": False,
                }
            if isinstance(parsed, dict) and "content" in parsed:
                return shape_result(parsed, self.output_limit)
            return {
                "content": [{"type": "text", "text": _truncate_text(out, self.output_limit)}],
                "isError": False,
            }
        return {
            "content": [{"type": "text", "text": _truncate_text(str(out), self.output_limit)}],
            "isError": False,
        }

    def _forward_call(self, name: str, args: dict) -> dict:
        self._ensure_downstream()
        resp = self.downstream.request("tools/call", {"name": name, "arguments": args})
        if "error" in resp:
            err = resp["error"]
            raise RuntimeError(f"downstream error {err.get('code')}: {err.get('message')}")
        answer = resp.get("result")
        if answer is None:
            answer = {"content": [], "isError": False}
        if not isinstance(answer, dict):
            answer = {"content": [{"type": "text", "text": str(answer)}], "isError": False}
        return shape_result(answer, self.output_limit)

    def resume_run(self, rid: str) -> dict | None:
        """Resume a waiting mcp_proxy_tool run (after approval/denial)."""
        with self._run_lock:
            return self._resume_run_locked(rid)

    def _resume_run_locked(self, rid: str) -> dict | None:
        try:
            run_info = self.rt.get(rid)
        except KeyError:
            return None
        if run_info.agent != "mcp_proxy_tool" or run_info.status not in (WAITING, ATTENTION):
            return {"status": run_info.status}
        spec = json.loads(run_info.input)
        if spec.get("server") not in (None, self.server_id):
            return {"status": run_info.status}  # another proxy's server
        name = spec["tool"]
        args = spec.get("args") or {}
        desc = self._tool_desc(name)
        writes = _is_write_tool(desc)
        # execute resumes from journal; approval digest is enforced by Context.approval()
        run_info = self.rt.execute(rid, self._make_body(name, args, writes))
        digest = spec.get("digest") or approval_digest(name, args)
        self._audit(
            event="tool_resume",
            tool=name,
            digest=digest,
            run_id=rid,
            outcome=run_info.status,
            error=redact_secrets((run_info.error or "")[:500]) if run_info.error else None,
        )
        return {"status": run_info.status, "output": run_info.output, "error": run_info.error}

    def resume_approved(self) -> int:
        """Resume proxy runs that a person has dealt with: an approval was decided, or a write
        that was cut off was settled."""
        with self._run_lock:
            return self._resume_approved_locked()

    def _resume_approved_locked(self) -> int:
        self.rt.mark_stalled()
        rows = self.rt.db.execute(
            "SELECT id, input, status, error FROM runs2 WHERE agent=? AND status IN (?,?)",
            ("mcp_proxy_tool", WAITING, ATTENTION),
        ).fetchall()
        n = 0
        for rid, spec, status, error in rows:
            if json.loads(spec).get("server") not in (None, self.server_id):
                continue
            if status == ATTENTION:
                unsettled = self.rt.db.execute(
                    "SELECT 1 FROM steps WHERE run_id=? AND kind='tool' AND status='started'",
                    (rid,),
                ).fetchone()
                if unsettled or not any(why in (error or "") for why in (INTERRUPTED, STALLED)):
                    continue
                n += self._resumed(rid)
                continue
            pending = self.rt.db.execute(
                "SELECT COUNT(*) FROM approvals WHERE run_id=? AND status='pending'", (rid,)
            ).fetchone()[0]
            if pending != 0:
                continue
            # approved or denied; either way resume so body can observe decision
            decided = self.rt.db.execute(
                "SELECT COUNT(*) FROM approvals WHERE run_id=? AND status IN ('approved','denied')",
                (rid,),
            ).fetchone()[0]
            if decided == 0:
                continue
            n += self._resumed(rid)
        return n

    def _resumed(self, rid: str) -> bool:
        """One run that cannot continue must not hold up the others."""
        try:
            self.resume_run(rid)
        except Exception as exc:  # noqa: BLE001 - best-effort; next poll can retry
            print(f"[foreman-proxy] resume {rid} failed: {exc}", file=sys.stderr)
            return False
        return True

    def start_watcher(self, interval: float = 0.5) -> None:
        if self._watch_thread and self._watch_thread.is_alive():
            return
        self._watch_stop.clear()

        def loop() -> None:
            while not self._watch_stop.is_set():
                try:
                    self.resume_approved()
                except Exception as exc:  # noqa: BLE001 - report, keep watching
                    print(f"[foreman-proxy] watcher resume failed: {exc}", file=sys.stderr)
                self._watch_stop.wait(interval)

        self._watch_thread = threading.Thread(target=loop, name="foreman-proxy-resume", daemon=True)
        self._watch_thread.start()

    def stop_watcher(self) -> None:
        self._watch_stop.set()
        t = self._watch_thread
        if t and t.is_alive():
            t.join(timeout=2)
        self._watch_thread = None

    def serve(self, inp: IO[str] = sys.stdin, out: IO[str] = sys.stdout) -> None:
        self.start_watcher()
        try:
            for line in inp:
                line = line.strip()
                if not line:
                    continue
                reply = rpc_line(self.handle, line)
                if reply is not None:
                    out.write(reply + "\n")
                    out.flush()
        finally:
            self.stop_watcher()
