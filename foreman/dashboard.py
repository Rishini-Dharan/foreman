"""Local dashboard: `foreman serve` -> http://127.0.0.1:8765

Stdlib HTTP server + one static page. JSON API, live updates over SSE, approvals inbox.

Security model (it can approve actions, so treat it as an attack surface):
  - binds 127.0.0.1 only by default
  - Host header must be localhost/127.0.0.1:<port>   (blocks DNS rebinding)
  - every /api call needs the per-launch token        (blocks CSRF from other sites;
    the token is only in the page, which other origins cannot read)
  - no CORS headers are ever sent

With OIDC configured ($FOREMAN_OIDC_ISSUER + $FOREMAN_OIDC_CLIENT_ID) the page needs a
login instead of embedding the launch token: `/auth/login` -> provider -> `/auth/callback`
sets an HttpOnly, SameSite=Lax session cookie, and every write also needs the session's
CSRF value (the page puts it in the same header it used for the launch token). A signed-in
page also shows the user and lets them create and revoke their own scoped API tokens.
"""

from __future__ import annotations

import json
import os
import re
import secrets
import sqlite3
import statistics
import threading
import time
from collections.abc import Callable
from contextlib import contextmanager, nullcontext
from http.cookies import CookieError, SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from . import auth
from .db import connect_db, is_pg_url
from .errors import CannotResume
from .runtime import ATTENTION, DONE, FAILED, INTERRUPTED, WAITING, Runtime
from .store import Store

STATIC = Path(__file__).parent / "static" / "dashboard.html"


class App:
    """Everything the handler needs; pure functions over a DB path (easy to test)."""

    def __init__(
        self,
        db_path: Path,
        home: Path,
        on_approved: Callable[[str], None] | None = None,
        oidc: auth.OIDC | None = None,
    ):
        self.db_path = db_path if is_pg_url(db_path) else Path(db_path)
        self.home = Path(home)
        self.token = secrets.token_urlsafe(24)
        self.oidc = oidc
        self.on_approved = on_approved or (lambda rid: None)
        self._logins: dict[str, tuple[str, str, float, str]] = {}  # by state
        self._logins_lock = threading.Lock()
        self._swept = 0.0
        Store(self.db_path if is_pg_url(db_path) else str(self.db_path)).close()  # llm_calls
        with self.connect() as c:
            c.execute("PRAGMA journal_mode=WAL")
            Runtime(c)  # ensure schema
            auth.AuthStore.ensure_schema(c)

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
        return connect_db(self.db_path, timeout=10)

    # --- identity ---------------------------------------------------------------------
    def begin_login(self, redirect_uri: str, browser: str) -> str:
        """Start an authorization-code flow; the state is single-use and short-lived.

        `browser` is the secret in this browser's login cookie. `state` alone would let an
        attacker send someone their own callback link and sign them in as the attacker."""
        if not self.oidc:
            raise auth.AuthError("OIDC is not configured")
        state = secrets.token_urlsafe(24)
        nonce = secrets.token_urlsafe(24)
        verifier = secrets.token_urlsafe(48)
        now = time.time()
        with self._logins_lock:
            self._logins = {k: v for k, v in self._logins.items() if v[2] > now}
            if len(self._logins) > 512:  # unauthenticated growth guard
                self._logins.clear()
            self._logins[state] = (nonce, verifier, now + auth.LOGIN_TTL, browser)
        return self.oidc.authorize_url(state, nonce, verifier, redirect_uri)

    def finish_login(
        self, code: str, state: str, redirect_uri: str, browser: str
    ) -> tuple[str, str, float, dict]:
        """Verify the callback and create a session. Returns (sid, csrf, ttl, user)."""
        if not self.oidc:
            raise auth.AuthError("OIDC is not configured")
        with self._logins_lock:
            entry = self._logins.pop(state, None)
        if not entry or entry[2] < time.time():
            raise auth.AuthError("unknown or expired login state")
        nonce, verifier, _, started_by = entry
        if not secrets.compare_digest(browser.encode(), started_by.encode()):
            raise auth.AuthError(
                "this sign-in was not started in this browser; open the dashboard and try again"
            )
        claims = self.oidc.exchange(code, verifier, redirect_uri, nonce)
        sub = claims.get("sub")
        if not sub:
            raise auth.AuthError("id_token has no sub")
        with self.connect() as c:
            store = auth.AuthStore(c)
            user = store.upsert_user(
                sub,
                claims.get("email") or "",
                claims.get("name") or claims.get("preferred_username") or "",
            )
            sid, csrf, ttl = store.session_create(sub)
        return sid, csrf, ttl, user

    def session_info(self, headers) -> dict | None:
        sid = _cookie(headers, auth.SESSION_COOKIE)
        if not sid:
            return None
        with self.connect() as c:
            return auth.AuthStore(c).session_get(sid)

    def logout(self, headers) -> None:
        sid = _cookie(headers, auth.SESSION_COOKIE)
        if sid:
            with self.connect() as c:
                auth.AuthStore(c).session_delete(sid)

    def principal(self, headers, query: dict, write: bool = False) -> dict | None:
        """Who is calling: launch token (local), browser session, or scoped API token."""
        header = headers.get("X-Foreman-Token") or ""
        given = header or ("" if write else (query.get("t") or [""])[0])
        # compare bytes: compare_digest(str, str) raises on non-ASCII input, which
        # would drop the connection instead of answering 403 like any bad token
        if given and secrets.compare_digest(given.encode(), self.token.encode()):
            return {"kind": "local", "user": None, "scopes": auth.ALL_SCOPES}
        with self.connect() as c:
            store = auth.AuthStore(c)
            sess = store.session_get(_cookie(headers, auth.SESSION_COOKIE))
            if sess:
                if write and not secrets.compare_digest(given.encode(), sess["csrf"].encode()):
                    return None  # cookie + custom header = CSRF-safe
                return {"kind": "session", "user": sess["user"], "scopes": auth.ALL_SCOPES}
            if given:
                token = store.token_lookup(given)
                if token and (auth.APPROVE if write else auth.READ) in token["scopes"]:
                    return {"kind": "token", "user": token, "scopes": token["scopes"]}
        return None

    # --- API token management (signed-in users only) -----------------------------------
    def list_tokens(self, sub: str) -> list[dict]:
        with self.connect() as c:
            return auth.AuthStore(c).token_list(sub)

    def create_token(self, sub: str, name: str, scopes, ttl: float | None) -> tuple[str, dict]:
        with self.connect() as c:
            return auth.AuthStore(c).token_create(sub, name, scopes, ttl)

    def revoke_token(self, token_id: str, sub: str) -> bool:
        with self.connect() as c:
            return auth.AuthStore(c).token_revoke(token_id, sub)

    # --- read models -----------------------------------------------------------------
    def summary(self, user_sub: str | None = None) -> dict:
        with self.connect() as c:
            self._sweep(c)
            day0 = time.time() - 86400
            week0 = time.time() - 7 * 86400
            if user_sub is None:
                runs_today = c.execute(
                    "SELECT COUNT(*) FROM runs2 WHERE created > ?", (day0,)
                ).fetchone()[0]
                pending = c.execute(
                    "SELECT COUNT(*) FROM approvals WHERE status='pending'"
                ).fetchone()[0]
                failed = c.execute(
                    "SELECT COUNT(*) FROM runs2 WHERE status IN "
                    "('failed','needs_attention') AND created > ?",
                    (week0,),
                ).fetchone()[0]
            else:
                runs_today = c.execute(
                    "SELECT COUNT(*) FROM runs2 r JOIN run_owners o ON o.run_id=r.id "
                    "WHERE o.owner=? AND r.created > ?",
                    (user_sub, day0),
                ).fetchone()[0]
                pending = c.execute(
                    "SELECT COUNT(*) FROM approvals a JOIN run_owners o ON o.run_id=a.run_id "
                    "WHERE o.owner=? AND a.status='pending'",
                    (user_sub,),
                ).fetchone()[0]
                failed = c.execute(
                    "SELECT COUNT(*) FROM runs2 r JOIN run_owners o ON o.run_id=r.id "
                    "WHERE o.owner=? AND r.status IN ('failed','needs_attention') "
                    "AND r.created > ?",
                    (user_sub, week0),
                ).fetchone()[0]
            # A signed-in user sees their own calls only, like /api/spend and /api/evals.
            mine, who = "", ()  # type: tuple[str, tuple]
            if user_sub is not None:
                mine = " AND run_id IN (SELECT run_id FROM run_owners WHERE owner=?)"
                who = (user_sub,)
            spend = c.execute(
                "SELECT COALESCE(SUM(cost_usd),0), COUNT(*) FROM llm_calls WHERE ts > ?" + mine,
                (week0, *who),
            ).fetchone()
            lat = [
                r[0]
                for r in c.execute(
                    f"SELECT latency_ms FROM llm_calls WHERE ok=1 AND cached=0{mine} "
                    "ORDER BY id DESC LIMIT 500",
                    who,
                )
            ]
        ev = self.eval_history(user_sub)
        return {
            "runs_today": runs_today,
            "pending": pending,
            "failed_7d": failed,
            "spend_7d": round(spend[0], 5),
            "calls_7d": spend[1],
            "p50_ms": round(statistics.median(lat)) if lat else None,
            "p95_ms": round(statistics.quantiles(lat, n=20)[-1]) if len(lat) >= 20 else None,
            "eval": ev[-1] if ev else None,
        }

    def runs(self, n: int = 50, user_sub: str | None = None) -> list[dict]:
        with self.connect() as c:
            if user_sub is None:
                rows = c.execute(
                    "SELECT id, agent, input, status, created, updated FROM runs2 "
                    "ORDER BY created DESC LIMIT ?",
                    (n,),
                ).fetchall()
            else:
                rows = c.execute(
                    "SELECT r.id, r.agent, r.input, r.status, r.created, r.updated FROM runs2 r "
                    "JOIN run_owners o ON o.run_id=r.id WHERE o.owner=? "
                    "ORDER BY r.created DESC LIMIT ?",
                    (user_sub, n),
                ).fetchall()
        return [
            {
                "id": r[0],
                "agent": r[1],
                "input": r[2][:200],
                "status": r[3],
                "created": r[4],
                "updated": r[5],
            }
            for r in rows
        ]

    def run(self, rid: str, user_sub: str | None = None) -> dict | None:
        with self.connect() as c:
            r = c.execute(
                "SELECT id, agent, input, status, output, error, created, updated "
                "FROM runs2 WHERE id=?",
                (rid,),
            ).fetchone()
            if not r:
                return None
            if user_sub is not None:
                owner = c.execute("SELECT owner FROM run_owners WHERE run_id=?", (rid,)).fetchone()
                if not owner or owner[0] != user_sub:
                    return None
            steps = c.execute(
                "SELECT seq, kind, name, input, status, output, started, finished "
                "FROM steps WHERE run_id=? ORDER BY seq",
                (rid,),
            ).fetchall()
            resumable = self._why_not_resumable(c, rid, r[1], r[3]) is None
        return {
            "resumable": resumable,
            "id": r[0],
            "agent": r[1],
            "input": r[2],
            "status": r[3],
            "output": r[4],
            "error": r[5],
            "created": r[6],
            "updated": r[7],
            "steps": [
                {
                    "seq": s[0],
                    "kind": s[1],
                    "name": s[2],
                    "input": (s[3] or "")[:2000],
                    "status": s[4],
                    "output": (s[5] or "")[:4000],
                    "ms": round((s[7] - s[6]) * 1000) if s[6] and s[7] else None,
                }
                for s in steps
            ],
        }

    def approvals(self, user_sub: str | None = None) -> list[dict]:
        with self.connect() as c:
            if user_sub is None:
                rows = c.execute(
                    "SELECT id, run_id, tool, args, created FROM approvals "
                    "WHERE status='pending' ORDER BY id"
                ).fetchall()
            else:
                rows = c.execute(
                    "SELECT a.id, a.run_id, a.tool, a.args, a.created FROM approvals a "
                    "JOIN run_owners o ON o.run_id=a.run_id "
                    "WHERE o.owner=? AND a.status='pending' ORDER BY a.id",
                    (user_sub,),
                ).fetchall()
        return [
            {"id": a, "run_id": r, "tool": t, "args": json.loads(x), "created": ts}
            for a, r, t, x, ts in rows
        ]

    def interrupted(self, user_sub: str | None = None) -> list[dict]:
        """Writes that a crash cut off: only a person can find out whether they happened."""
        sql = (
            "SELECT r.id, s.name, s.input, s.started FROM runs2 r "
            "JOIN steps s ON s.run_id=r.id AND s.kind='tool' AND s.status='started' "
            "WHERE r.status=? AND r.error LIKE ?"
        )
        params: tuple[object, ...] = (ATTENTION, f"%{INTERRUPTED}%")
        if user_sub is not None:
            sql += " AND r.id IN (SELECT run_id FROM run_owners WHERE owner=?)"
            params += (user_sub,)
        with self.connect() as c:
            rows = c.execute(sql + " ORDER BY s.started", params).fetchall()
        return [
            {"run_id": r, "tool": t, "args": json.loads(x), "started": ts} for r, t, x, ts in rows
        ]

    def spend(self, days: int = 14, user_sub: str | None = None) -> list[dict]:
        with self.connect() as c:
            if user_sub is None:
                rows = {
                    d: (cost, n)
                    for d, cost, n in c.execute(
                        "SELECT date(ts,'unixepoch','localtime'), SUM(cost_usd), "
                        "COUNT(*) FROM llm_calls WHERE ts > ? GROUP BY 1",
                        (time.time() - days * 86400,),
                    )
                }
            else:
                rows = {
                    d: (cost, n)
                    for d, cost, n in c.execute(
                        "SELECT date(lc.ts,'unixepoch','localtime'), SUM(lc.cost_usd), COUNT(*) "
                        "FROM llm_calls lc JOIN runs2 r ON lc.run_id = r.id "
                        "JOIN run_owners o ON o.run_id = r.id "
                        "WHERE lc.ts > ? AND o.owner = ? GROUP BY 1",
                        (time.time() - days * 86400, user_sub),
                    )
                }
        out = []
        for i in range(days - 1, -1, -1):
            d = time.strftime("%Y-%m-%d", time.localtime(time.time() - i * 86400))
            cost, n = rows.get(d, (0, 0))
            out.append({"day": d, "cost": round(cost or 0, 5), "calls": n})
        return out

    def eval_history(self, user_sub: str | None = None) -> list[dict]:
        f = self.home / "eval_history.jsonl"
        if not f.exists():
            return []
        lines = f.read_text(encoding="utf-8").splitlines()[-60:]
        out = [json.loads(ln) for ln in lines if ln.strip()]
        if user_sub is None:
            return out  # local/single-user mode: all entries
        return [e for e in out if e.get("sub") == user_sub]  # shared: only this owner's

    def _sweep(self, c) -> None:
        """Now and then, look for runs whose process died; nothing else would notice them."""
        if time.monotonic() - self._swept > 15:
            self._swept = time.monotonic()
            Runtime(c).mark_stalled()

    def version(self, user_sub: str | None = None, db=None) -> str:
        """Cheap change detector for SSE. `db` reuses the stream's own connection."""
        with nullcontext(db) if db is not None else self.connect() as c:
            self._sweep(c)
            if user_sub is None:
                a = c.execute("SELECT COALESCE(MAX(updated),0), COUNT(*) FROM runs2").fetchone()
                b = c.execute(
                    "SELECT COUNT(*), COALESCE(MAX(id),0) FROM approvals WHERE status='pending'"
                ).fetchone()
                # both are indexed; row ids would miss a step that finishes
                s = c.execute(
                    "SELECT COALESCE((SELECT MAX(started) FROM steps),0), "
                    "COALESCE((SELECT MAX(finished) FROM steps),0)"
                ).fetchone()
            else:
                a = c.execute(
                    "SELECT COALESCE(MAX(r.updated),0), COUNT(*) FROM runs2 r "
                    "JOIN run_owners o ON o.run_id=r.id WHERE o.owner=?",
                    (user_sub,),
                ).fetchone()
                b = c.execute(
                    "SELECT COUNT(*), COALESCE(MAX(a.id),0) FROM approvals a "
                    "JOIN run_owners o ON o.run_id=a.run_id "
                    "WHERE o.owner=? AND a.status='pending'",
                    (user_sub,),
                ).fetchone()
                s = c.execute(
                    "SELECT COALESCE(MAX(s.started),0), COALESCE(MAX(s.finished),0) FROM steps s "
                    "JOIN run_owners o ON o.run_id=s.run_id WHERE o.owner=?",
                    (user_sub,),
                ).fetchone()
        return f"{a[0]}:{a[1]}:{b[0]}:{b[1]}:{s[0]}:{s[1]}"

    # --- commands --------------------------------------------------------------------
    @staticmethod
    def _why_not_resumable(c, rid: str, agent: str, status: str) -> str | None:
        if agent == "mcp_proxy_tool":
            return "the `foreman proxy` process continues this run itself"
        # A plan waits for what its child runs wait for.
        family = (rid, f"{rid}.%")
        if status not in (FAILED, ATTENTION, WAITING):
            retry = (
                status == DONE
                and c.execute(
                    "SELECT 1 FROM runs2 WHERE id LIKE ? AND status=?", (family[1], FAILED)
                ).fetchone()
            )  # a finished plan can try its failed steps again
            if not retry:
                return f"run {rid} is {status}"
        if c.execute(
            "SELECT 1 FROM approvals WHERE status='pending' AND (run_id=? OR run_id LIKE ?)", family
        ).fetchone():
            return f"run {rid} waits for an approval"
        if c.execute(
            "SELECT 1 FROM steps s JOIN runs2 r ON r.id=s.run_id WHERE s.kind='tool' "
            "AND s.status='started' AND COALESCE(s.writes,1)=1 AND r.status=? "
            "AND (r.id=? OR r.id LIKE ?)",
            (ATTENTION, *family),
        ).fetchone():
            return f"say first what happened to the interrupted write of run {rid}"
        return None

    def resume(self, rid: str, user_sub: str | None = None) -> str:
        with self.connect() as c:
            rt = Runtime(c)
            info = rt.get(rid)
            if user_sub is not None and rt.owner(rid) != user_sub:
                raise PermissionError("this run belongs to another user")
            if why := self._why_not_resumable(c, rid, info.agent, info.status):
                raise CannotResume(why)
        threading.Thread(target=self.on_approved, args=(rid,), daemon=True).start()
        return rid

    def decide(self, approval_id: int, approve: bool, user_sub: str | None = None) -> str:
        with self.connect() as c:
            if user_sub is not None:
                owner = c.execute(
                    "SELECT o.owner FROM approvals a JOIN run_owners o ON o.run_id=a.run_id "
                    "WHERE a.id=?",
                    (approval_id,),
                ).fetchone()
                if not owner or owner[0] != user_sub:
                    raise PermissionError("this approval belongs to another user")
            rid = Runtime(c).decide(approval_id, approve)
        threading.Thread(target=self.on_approved, args=(rid,), daemon=True).start()
        return rid

    def settle(self, rid: str, answer: str, user_sub: str | None = None) -> str:
        with self.connect() as c:
            rt = Runtime(c)
            if user_sub is not None and rt.owner(rid) != user_sub:
                raise PermissionError("this run belongs to another user")
            rt.settle(rid, answer)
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
            extra = {
                h.strip().lower()
                for h in os.environ.get("FOREMAN_ALLOWED_HOSTS", "").split(",")
                if h.strip()
            }
            return host in {f"127.0.0.1:{port_ref[0]}", f"localhost:{port_ref[0]}"} | extra

        def _base_url(self) -> str:
            forwarded = (self.headers.get("X-Forwarded-Proto") or "").split(",")[0].strip()
            proto = "https" if forwarded.lower() == "https" else "http"
            host = self.headers.get("Host") or f"127.0.0.1:{port_ref[0]}"
            return f"{proto}://{host}"

        def _redirect_uri(self) -> str:
            """Configured callback wins (proxies see a different host); else derive it."""
            if app.oidc and app.oidc.redirect_uri:
                return app.oidc.redirect_uri
            return self._base_url() + "/auth/callback"

        def _redirect(self, location: str, cookie: str | None = None) -> None:
            self.send_response(302)
            # a line break would start a new header
            self.send_header("Location", location.replace("\r", "").replace("\n", ""))
            if cookie:
                self.send_header("Set-Cookie", cookie)
            self.send_header("Content-Length", "0")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()

        def _set_cookie(self, name: str, value: str, ttl: float) -> str:
            secure = "; Secure" if self._base_url().startswith("https://") else ""
            return f"{name}={value}; HttpOnly; SameSite=Lax; Path=/; Max-Age={int(ttl)}{secure}"

        def _login(self, moved: bool) -> None:
            target = self._redirect_uri()
            url = urlparse(target)
            host = (self.headers.get("Host") or "").lower()
            if url.netloc.lower() != host and url.path.endswith("/auth/callback") and not moved:
                # The provider returns to another host name (localhost vs 127.0.0.1), which
                # would not get this one's cookie: start there. Once only, because a proxy
                # that rewrites Host never matches.
                path = url.path.removesuffix("callback") + "login"
                return self._redirect(f"{url.scheme}://{url.netloc}{path}?moved=1")
            # Reuse the cookie so that a second login tab does not break the first.
            browser = _cookie(self.headers, auth.LOGIN_COOKIE)
            if not re.fullmatch(r"[\w-]{43}", browser, re.ASCII):
                browser = secrets.token_urlsafe(32)
            try:
                location = app.begin_login(target, browser)
            except auth.AuthError as e:
                return self._json({"error": str(e)}, 502)
            self._redirect(
                location, cookie=self._set_cookie(auth.LOGIN_COOKIE, browser, auth.LOGIN_TTL)
            )

        def _send(self, code: int, body: bytes, ctype: str = "application/json"):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header(
                "Content-Security-Policy",
                "default-src 'self'; style-src 'self'; script-src 'self'; frame-ancestors 'none'",
            )
            self.end_headers()
            self.wfile.write(body)

        def _send_file(self, name: str, ctype: str) -> None:
            path = STATIC.parent / name
            try:
                body = path.read_bytes()
            except OSError:
                return self._json({"error": "not found"}, 404)
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            # The URL has no version, so a cached copy would outlive an upgrade.
            self.send_header("Cache-Control", "no-cache")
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
            if u.path == "/healthz":  # liveness only: no data, no token
                return self._send(200, b"ok", "text/plain")
            if u.path == "/static/dashboard.css":
                return self._send_file("dashboard.css", "text/css")
            if u.path == "/static/dashboard.js":
                return self._send_file("dashboard.js", "application/javascript")
            if u.path == "/auth/login":
                if not app.oidc:
                    return self._json({"error": "OIDC is not configured"}, 404)
                return self._login(moved="moved" in q)
            if u.path == "/auth/callback":
                if not app.oidc:
                    return self._json({"error": "OIDC is not configured"}, 404)
                if (q.get("error") or [""])[0]:
                    return self._json({"error": q["error"][0]}, 400)
                try:
                    sid, _csrf, ttl, _user = app.finish_login(
                        (q.get("code") or [""])[0],
                        (q.get("state") or [""])[0],
                        self._redirect_uri(),
                        _cookie(self.headers, auth.LOGIN_COOKIE),
                    )
                except auth.AuthError as e:
                    return self._json({"error": str(e)}, 400)
                return self._redirect("/", cookie=self._set_cookie(auth.SESSION_COOKIE, sid, ttl))
            if u.path == "/":
                if app.oidc:
                    sess = app.session_info(self.headers)
                    if not sess:
                        return self._redirect("/auth/login")
                    token = sess["csrf"]
                else:
                    token = app.token
                html = STATIC.read_text(encoding="utf-8").replace("__TOKEN__", token)
                return self._send(200, html.encode(), "text/html; charset=utf-8")
            if not u.path.startswith("/api/"):
                return self._json({"error": "not found"}, 404)
            principal = app.principal(self.headers, q)
            if not principal:
                return self._json({"error": "bad token"}, 403)
            p = u.path[5:]
            if p == "me":
                return self._json(_me(principal))
            if auth.READ not in principal["scopes"]:
                return self._json({"error": "read scope required"}, 403)
            user_sub = _sub(principal)
            if p == "tokens":
                if principal["kind"] != "session":
                    return self._json({"error": "sign in to manage API tokens"}, 403)
                assert user_sub is not None
                return self._json(app.list_tokens(user_sub))
            if p == "summary":
                return self._json(app.summary(user_sub))
            if p == "runs":
                try:
                    n = int((q.get("n") or ["50"])[0])
                except ValueError:
                    return self._json({"error": "n must be a number"}, 400)
                return self._json(app.runs(max(1, min(n, 200)), user_sub))
            if p.startswith("runs/"):
                r = app.run(p[5:], user_sub)
                return self._json(r) if r else self._json({"error": "no such run"}, 404)
            if p == "approvals":
                return self._json(app.approvals(user_sub))
            if p == "interrupted":
                return self._json(app.interrupted(user_sub))
            if p == "spend":
                return self._json(app.spend(user_sub=user_sub))
            if p == "evals":
                return self._json(app.eval_history(user_sub=user_sub))
            if p == "stream":
                return self._stream(user_sub)
            return self._json({"error": "not found"}, 404)

        def do_POST(self):
            if not self._host_ok():
                return self._json({"error": "bad host"}, 421)
            u = urlparse(self.path)
            if u.path == "/auth/logout":
                app.logout(self.headers)
                return self._redirect(
                    "/", cookie=f"{auth.SESSION_COOKIE}=; Max-Age=0; Path=/; HttpOnly; SameSite=Lax"
                )
            if not u.path.startswith("/api/"):
                return self._json({"error": "not found"}, 404)
            principal = app.principal(self.headers, {}, write=True)
            if not principal:
                return self._json({"error": "bad token"}, 403)
            if auth.APPROVE not in principal["scopes"]:
                return self._json({"error": "approve scope required"}, 403)
            if (self.headers.get("Content-Type") or "").split(";")[0] != "application/json":
                return self._json({"error": "json only"}, 415)
            try:
                length = max(0, min(int(self.headers.get("Content-Length") or 0), 10_000))
                body = json.loads(self.rfile.read(length) or b"{}")
            except ValueError:  # bad length, bad UTF-8 or bad JSON
                return self._json({"error": "bad json"}, 400)
            if not isinstance(body, dict):
                return self._json({"error": "expected a JSON object"}, 400)
            if u.path == "/api/tokens":
                if principal["kind"] != "session":
                    return self._json({"error": "sign in to manage API tokens"}, 403)
                try:
                    name, scopes, ttl = _token_request(body)
                except ValueError as e:
                    return self._json({"error": str(e)}, 400)
                sub = _sub(principal)
                assert sub is not None
                value, rec = app.create_token(sub, name, scopes, ttl)
                return self._json({"token": value, **_token_view(rec)})
            parts = u.path.split("/")
            if len(parts) == 5 and parts[1:3] == ["api", "tokens"] and parts[4] == "revoke":
                if principal["kind"] != "session":
                    return self._json({"error": "sign in to manage API tokens"}, 403)
                sub = _sub(principal)
                assert sub is not None
                if not app.revoke_token(parts[3], sub):
                    return self._json({"error": "no such token"}, 404)
                return self._json({"revoked": parts[3]})
            if len(parts) == 5 and parts[1:3] == ["api", "runs"] and parts[4] == "resume":
                try:
                    rid = app.resume(parts[3], _sub(principal))
                except PermissionError as e:
                    return self._json({"error": str(e)}, 403)
                except LookupError as e:
                    return self._json({"error": str(e)}, 409)
                return self._json({"run_id": rid, "resuming": True})
            settles = u.path.startswith("/api/interrupted/")
            if settles and body.get("answer") not in ("yes", "no", "retry"):
                return self._json({"error": "answer must be yes, no or retry"}, 400)
            if u.path.startswith("/api/approvals/") and not isinstance(body.get("approve"), bool):
                # bool("false") is True: never guess when the answer lets a write through
                return self._json({"error": "approve must be true or false"}, 400)
            if settles or u.path.startswith("/api/approvals/"):
                target = u.path.rsplit("/", 1)[1]
                try:
                    if settles:
                        rid = app.settle(target, body["answer"], _sub(principal))
                    else:
                        rid = app.decide(int(target), body["approve"], _sub(principal))
                except PermissionError as e:
                    return self._json({"error": str(e)}, 403)
                except (LookupError, ValueError) as e:  # unknown, or settled already
                    return self._json({"error": str(e)}, 409)
                except sqlite3.OperationalError as e:
                    # a long-running write outlasted the busy timeout: answer, don't drop
                    return self._json({"error": f"database busy, try again: {e}"}, 503)
                return self._json({"run_id": rid, "resuming": True})
            return self._json({"error": "not found"}, 404)

        def _stream(self, user_sub: str | None = None):
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            last = None
            # Connecting to Postgres every second is slow. A SQLite file must not stay open:
            # Windows could not delete it.
            db = connect_db(app.db_path) if is_pg_url(app.db_path) else None
            try:
                for _ in range(3600):  # reconnects after an hour; EventSource retries
                    v = app.version(user_sub, db)
                    if db is not None:
                        db.commit()  # or the next read would hold this transaction open
                    if v != last:
                        self.wfile.write(f"event: change\ndata: {v}\n\n".encode())
                        last = v
                    else:
                        self.wfile.write(b": ping\n\n")
                    self.wfile.flush()
                    time.sleep(1)
            except (
                BrokenPipeError,
                ConnectionResetError,
                ConnectionAbortedError,
                sqlite3.OperationalError,
            ):
                pass
            finally:
                if db is not None:
                    db.close()

    return Handler


def _cookie(headers, name: str) -> str:
    raw = headers.get("Cookie") or ""
    if not raw:
        return ""
    jar = SimpleCookie()
    try:
        jar.load(raw)
    except (CookieError, ValueError, KeyError, IndexError):
        # malformed cookie => treat as no session
        return ""
    morsel = jar.get(name)
    return morsel.value if morsel else ""


def _sub(principal: dict) -> str | None:
    user = principal.get("user")
    return None if principal["kind"] == "local" or not user else user.get("sub")


def _token_request(body: dict) -> tuple[str, frozenset, float | None]:
    """Validate a token-creation body. Defaults to read+run (approve is opt-in)."""
    name = body.get("name")
    if not isinstance(name, str) or not name.strip():
        raise ValueError("name is required")
    name = name.strip()
    if len(name) > 80:
        raise ValueError("name is too long (80 characters max)")
    raw = body.get("scopes", [auth.READ, auth.RUN])
    if not isinstance(raw, list) or not raw or not all(isinstance(s, str) for s in raw):
        raise ValueError("scopes must be a non-empty list of strings")
    scopes = frozenset(raw)
    unknown = scopes - auth.ALL_SCOPES
    if unknown:
        raise ValueError("unknown scopes: " + ", ".join(sorted(unknown)))
    days = body.get("expires_days")
    if days is not None and (
        isinstance(days, bool) or not isinstance(days, (int, float)) or not 0 < days <= 3650
    ):
        raise ValueError("expires_days must be between 0 and 3650")
    return name, scopes, (days * 86400 if days else None)


def _token_view(rec: dict) -> dict:
    """A token record for the API: no hash and no value (both stay server-side)."""
    return {
        "id": rec["id"],
        "name": rec["name"],
        "scopes": sorted(rec["scopes"]),
        "created": rec["created"],
        "expires": rec["expires"],
    }


def _me(principal: dict) -> dict:
    user = principal.get("user") or {"sub": "local", "email": None, "name": "launch token"}
    return {
        "authenticated": True,
        "via": principal["kind"],
        "user": {"sub": user.get("sub"), "email": user.get("email"), "name": user.get("name")},
        "scopes": sorted(principal["scopes"]),
    }


def serve(app: App, port: int = 8765, bind: str = "127.0.0.1") -> ThreadingHTTPServer:
    """Loopback by default. A non-loopback bind (Docker) is explicit; the Host allowlist
    and the per-launch token still guard the API."""
    port_ref = [port]
    httpd = ThreadingHTTPServer((bind, port), make_handler(app, port_ref))
    port_ref[0] = httpd.server_address[1]  # supports port=0 in tests
    httpd.daemon_threads = True
    return httpd
