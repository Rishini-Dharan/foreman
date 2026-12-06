"""Local dashboard: `foreman serve` -> http://127.0.0.1:8765

Stdlib HTTP server + one static page. JSON API, live updates over SSE, approvals inbox.

Security model (it can approve actions, so treat it as an attack surface):
  - binds 127.0.0.1 only
  - Host header must be localhost/127.0.0.1:<port>   (blocks DNS rebinding)
  - every /api call needs the per-launch token        (blocks CSRF from other sites;
    the token is only in the page, which other origins cannot read)
  - no CORS headers are ever sent
"""

from __future__ import annotations

import json
import os
import secrets
import sqlite3
import statistics
import threading
import time
from contextlib import contextmanager
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from .db import connect_db, is_pg_url
from .runtime import Runtime

STATIC = Path(__file__).parent / "static" / "dashboard.html"


class App:
    """Everything the handler needs; pure functions over a DB path (easy to test)."""

    def __init__(self, db_path: Path, home: Path, on_approved: Callable[[str], None] | None = None):
        self.db_path = db_path if is_pg_url(db_path) else Path(db_path)
        self.home = Path(home)
        self.token = secrets.token_urlsafe(24)
        self.on_approved = on_approved or (lambda rid: None)
        with self.connect() as c:
            c.execute("PRAGMA journal_mode=WAL")
            Runtime(c)  # ensure schema

    @contextmanager
    def connect(self):
        """One connection per request: committed and CLOSED on exit.
        (sqlite3's own `with conn:` only commits; it never closes.)"""
        c = self._open()
        try:
            yield c
            c.commit()
        finally:
            c.close()

    def _open(self) -> sqlite3.Connection:
        c = connect_db(self.db_path, timeout=10)
        c.execute("CREATE TABLE IF NOT EXISTS llm_calls (id INTEGER PRIMARY KEY, ts REAL, "
                  "provider TEXT, model TEXT, ok INTEGER, latency_ms REAL, prompt_tokens INTEGER, "
                  "completion_tokens INTEGER, cost_usd REAL, cached INTEGER, error TEXT)")
        return c

    # --- read models -----------------------------------------------------------------
    def summary(self) -> dict:
        with self.connect() as c:
            day0 = time.time() - 86400
            runs_today = c.execute("SELECT COUNT(*) FROM runs2 WHERE created > ?", (day0,)).fetchone()[0]
            pending = c.execute("SELECT COUNT(*) FROM approvals WHERE status='pending'").fetchone()[0]
            failed = c.execute("SELECT COUNT(*) FROM runs2 WHERE status IN ('failed','needs_attention') "
                               "AND created > ?", (time.time() - 7 * 86400,)).fetchone()[0]
            spend = c.execute("SELECT COALESCE(SUM(cost_usd),0), COUNT(*) FROM llm_calls "
                              "WHERE ts > ?", (time.time() - 7 * 86400,)).fetchone()
            lat = [r[0] for r in c.execute("SELECT latency_ms FROM llm_calls WHERE ok=1 AND cached=0 "
                                           "ORDER BY id DESC LIMIT 500")]
        ev = self.eval_history()
        return {"runs_today": runs_today, "pending": pending, "failed_7d": failed,
                "spend_7d": round(spend[0], 5), "calls_7d": spend[1],
                "p50_ms": round(statistics.median(lat)) if lat else None,
                "p95_ms": round(statistics.quantiles(lat, n=20)[-1]) if len(lat) >= 20 else None,
                "eval": ev[-1] if ev else None}

    def runs(self, n: int = 50) -> list[dict]:
        with self.connect() as c:
            rows = c.execute("SELECT id, agent, input, status, created, updated FROM runs2 "
                             "ORDER BY created DESC LIMIT ?", (n,)).fetchall()
        return [{"id": r[0], "agent": r[1], "input": r[2][:200], "status": r[3],
                 "created": r[4], "updated": r[5]} for r in rows]

    def run(self, rid: str) -> dict | None:
        with self.connect() as c:
            r = c.execute("SELECT id, agent, input, status, output, error, created, updated "
                          "FROM runs2 WHERE id=?", (rid,)).fetchone()
            if not r:
                return None
            steps = c.execute("SELECT seq, kind, name, input, status, output, started, finished "
                              "FROM steps WHERE run_id=? ORDER BY seq", (rid,)).fetchall()
        return {"id": r[0], "agent": r[1], "input": r[2], "status": r[3], "output": r[4],
                "error": r[5], "created": r[6], "updated": r[7],
                "steps": [{"seq": s[0], "kind": s[1], "name": s[2], "input": (s[3] or "")[:2000],
                           "status": s[4], "output": (s[5] or "")[:4000],
                           "ms": round((s[7] - s[6]) * 1000) if s[6] and s[7] else None}
                          for s in steps]}

    def approvals(self) -> list[dict]:
        with self.connect() as c:
            rows = c.execute("SELECT id, run_id, tool, args, created FROM approvals "
                             "WHERE status='pending' ORDER BY id").fetchall()
        return [{"id": a, "run_id": r, "tool": t, "args": json.loads(x), "created": ts}
                for a, r, t, x, ts in rows]

    def spend(self, days: int = 14) -> list[dict]:
        with self.connect() as c:
            rows = dict((d, (cost, n)) for d, cost, n in c.execute(
                "SELECT date(ts,'unixepoch','localtime'), SUM(cost_usd), COUNT(*) FROM llm_calls "
                "WHERE ts > ? GROUP BY 1", (time.time() - days * 86400,)))
        out = []
        for i in range(days - 1, -1, -1):
            d = time.strftime("%Y-%m-%d", time.localtime(time.time() - i * 86400))
            cost, n = rows.get(d, (0, 0))
            out.append({"day": d, "cost": round(cost or 0, 5), "calls": n})
        return out

    def eval_history(self) -> list[dict]:
        f = self.home / "eval_history.jsonl"
        if not f.exists():
            return []
        lines = f.read_text(encoding="utf-8").splitlines()[-60:]
        return [json.loads(ln) for ln in lines if ln.strip()]

    def version(self) -> str:
        """Cheap change detector for SSE."""
        with self.connect() as c:
            a = c.execute("SELECT COALESCE(MAX(updated),0), COUNT(*) FROM runs2").fetchone()
            b = c.execute("SELECT COUNT(*), COALESCE(MAX(id),0) FROM approvals "
                          "WHERE status='pending'").fetchone()
            s = c.execute("SELECT COALESCE(MAX(rowid),0) FROM steps").fetchone()
        return f"{a[0]}:{a[1]}:{b[0]}:{b[1]}:{s[0]}"

    # --- commands --------------------------------------------------------------------
    def decide(self, approval_id: int, approve: bool) -> str:
        with self.connect() as c:
            rid = Runtime(c).decide(approval_id, approve)
        threading.Thread(target=self.on_approved, args=(rid,), daemon=True).start()
        return rid


def make_handler(app: App, port_ref: list[int]):
    class Handler(BaseHTTPRequestHandler):
        server_version = "foreman"

        def log_message(self, *a):
            pass

        # --- guards ------------------------------------------------------------------
        def _host_ok(self) -> bool:
            host = (self.headers.get("Host") or "").lower()
            extra = {h.strip().lower() for h in os.environ.get("FOREMAN_ALLOWED_HOSTS", "").split(",")
                     if h.strip()}
            return host in {f"127.0.0.1:{port_ref[0]}", f"localhost:{port_ref[0]}"} | extra

        def _token_ok(self, q: dict) -> bool:
            given = self.headers.get("X-Foreman-Token") or (q.get("t") or [""])[0]
            # compare bytes: compare_digest(str, str) raises on non-ASCII input, which
            # would drop the connection instead of answering 403 like any bad token
            return secrets.compare_digest(given.encode(), app.token.encode())

        def _send(self, code: int, body: bytes, ctype: str = "application/json"):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Content-Security-Policy",
                             "default-src 'self'; style-src 'self' 'unsafe-inline'; "
                             "script-src 'self' 'unsafe-inline'; frame-ancestors 'none'")
            self.end_headers()
            self.wfile.write(body)

        def _json(self, obj, code: int = 200):
            self._send(code, json.dumps(obj, default=str).encode())

        # --- routes ------------------------------------------------------------------
        def do_GET(self):
            if not self._host_ok():
                return self._json({"error": "bad host"}, 421)
            u = urlparse(self.path)
            q = parse_qs(u.query)
            if u.path == "/healthz":           # liveness only: no data, no token
                return self._send(200, b"ok", "text/plain")
            if u.path == "/":
                html = STATIC.read_text(encoding="utf-8").replace("__TOKEN__", app.token)
                return self._send(200, html.encode(), "text/html; charset=utf-8")
            if not u.path.startswith("/api/"):
                return self._json({"error": "not found"}, 404)
            if not self._token_ok(q):
                return self._json({"error": "bad token"}, 403)
            p = u.path[5:]
            if p == "summary":
                return self._json(app.summary())
            if p == "runs":
                return self._json(app.runs(int((q.get("n") or ["50"])[0])))
            if p.startswith("runs/"):
                r = app.run(p[5:])
                return self._json(r) if r else self._json({"error": "no such run"}, 404)
            if p == "approvals":
                return self._json(app.approvals())
            if p == "spend":
                return self._json(app.spend())
            if p == "evals":
                return self._json(app.eval_history())
            if p == "stream":
                return self._stream()
            return self._json({"error": "not found"}, 404)

        def do_POST(self):
            if not self._host_ok():
                return self._json({"error": "bad host"}, 421)
            u = urlparse(self.path)
            if not self._token_ok({}):          # header only for writes
                return self._json({"error": "bad token"}, 403)
            if (self.headers.get("Content-Type") or "").split(";")[0] != "application/json":
                return self._json({"error": "json only"}, 415)
            length = min(int(self.headers.get("Content-Length") or 0), 10_000)
            try:
                body = json.loads(self.rfile.read(length) or b"{}")
            except json.JSONDecodeError:
                return self._json({"error": "bad json"}, 400)
            if u.path.startswith("/api/approvals/"):
                try:
                    rid = app.decide(int(u.path.rsplit("/", 1)[1]), bool(body.get("approve")))
                except (KeyError, ValueError) as e:
                    return self._json({"error": str(e)}, 409)
                return self._json({"run_id": rid, "resuming": True})
            return self._json({"error": "not found"}, 404)

        def _stream(self):
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            last = None
            try:
                for _ in range(3600):           # reconnects after an hour; EventSource retries
                    v = app.version()
                    if v != last:
                        self.wfile.write(f"event: change\ndata: {v}\n\n".encode())
                        last = v
                    else:
                        self.wfile.write(b": ping\n\n")
                    self.wfile.flush()
                    time.sleep(1)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                pass

    return Handler


def serve(app: App, port: int = 8765, bind: str = "127.0.0.1") -> ThreadingHTTPServer:
    """Loopback by default. A non-loopback bind (Docker) is explicit; the Host allowlist
    and the per-launch token still guard the API."""
    port_ref = [port]
    httpd = ThreadingHTTPServer((bind, port), make_handler(app, port_ref))
    port_ref[0] = httpd.server_address[1]     # supports port=0 in tests
    httpd.daemon_threads = True
    return httpd
