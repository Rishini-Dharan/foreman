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
import re
import secrets
import sqlite3
import statistics
import sys
import threading
import time
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager, nullcontext, suppress
from email.message import Message
from http.cookies import CookieError, SimpleCookie
from http.server import ThreadingHTTPServer
from pathlib import Path
from typing import Any, ClassVar
from urllib.parse import parse_qs, urlparse

from . import auth, web
from .db import connect_db, is_pg_url
from .errors import CannotResume
from .runtime import ATTENTION, DONE, FAILED, INTERRUPTED, WAITING, Runtime
from .shaping import whole_number
from .store import Store
from .web import GuardedHandler

STATIC = Path(__file__).parent / "static" / "dashboard.html"
MAX_PAGE = 200  # rows one API call returns


class App:
    """Everything the handler needs; pure functions over a DB path (easy to test)."""

    def __init__(
        self,
        db_path: str | Path,
        home: Path,
        on_approved: Callable[[str], None] | None = None,
        oidc: auth.OIDC | None = None,
    ) -> None:
        self.db_path = db_path if is_pg_url(db_path) else Path(db_path)
        self.home = Path(home)
        self.token = secrets.token_urlsafe(24)
        self.oidc = oidc
        self.sign_in = True  # False ends sessions from when a provider was configured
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
    def connect(self) -> Iterator[Any]:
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

    def _users(self, db: Any) -> auth.AuthStore:
        return auth.AuthStore(db, may_use=self.oidc.may_use if self.oidc else None)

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
    ) -> tuple[str, str, float, auth.User]:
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
            store = self._users(c)
            user = store.upsert_user(
                sub,
                claims.get("email") or "",
                claims.get("name") or claims.get("preferred_username") or "",
                claims.get("email_verified") in (True, "true"),
            )
            sid, csrf, ttl = store.session_create(sub)
        return sid, csrf, ttl, user

    def session_info(self, headers: Message) -> auth.Session | None:
        sid = _cookie(headers, auth.SESSION_COOKIE)
        if not sid:
            return None
        with self.connect() as c:
            return self._users(c).session_get(sid)

    def logout(self, headers: Message) -> None:
        sid = _cookie(headers, auth.SESSION_COOKIE)
        if sid:
            with self.connect() as c:
                self._users(c).session_delete(sid)

    def principal(self, headers: Message, query: dict, write: bool = False) -> dict | None:
        """Who is calling: launch token (local), browser session, or scoped API token."""
        given = headers.get("X-Foreman-Token") or ""
        # EventSource cannot send a header. Only this launch's own token may be in a URL:
        # proxies log URLs, and an API token stays valid for months.
        in_url = "" if write or given else (query.get("t") or [""])[0]
        # compare bytes: compare_digest(str, str) raises on non-ASCII input, which
        # would drop the connection instead of answering 403 like any bad token
        launch = given or in_url
        if launch and secrets.compare_digest(launch.encode(), self.token.encode()):
            return {"kind": "local", "user": None, "scopes": auth.ALL_SCOPES}
        with self.connect() as c:
            store = self._users(c)
            sess = self.sign_in and store.session_get(_cookie(headers, auth.SESSION_COOKIE))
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
    def list_tokens(self, sub: str) -> list[auth.TokenRow]:
        with self.connect() as c:
            return self._users(c).token_list(sub)

    def create_token(
        self, sub: str, name: str, scopes: Iterable[str], ttl: float | None
    ) -> tuple[str, auth.TokenRecord]:
        with self.connect() as c:
            return self._users(c).token_create(sub, name, scopes, ttl)

    def revoke_token(self, token_id: str, sub: str) -> bool:
        with self.connect() as c:
            return self._users(c).token_revoke(token_id, sub)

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

    def approvals(
        self, user_sub: str | None = None, limit: int = MAX_PAGE, offset: int = 0
    ) -> list[dict]:
        with self.connect() as c:
            if user_sub is None:
                rows = c.execute(
                    "SELECT id, run_id, tool, args, created FROM approvals "
                    "WHERE status='pending' ORDER BY id LIMIT ? OFFSET ?",
                    (limit, offset),
                ).fetchall()
            else:
                rows = c.execute(
                    "SELECT a.id, a.run_id, a.tool, a.args, a.created FROM approvals a "
                    "JOIN run_owners o ON o.run_id=a.run_id "
                    "WHERE o.owner=? AND a.status='pending' ORDER BY a.id LIMIT ? OFFSET ?",
                    (user_sub, limit, offset),
                ).fetchall()
        return [
            {"id": a, "run_id": r, "tool": t, "args": json.loads(x), "created": ts}
            for a, r, t, x, ts in rows
        ]

    def interrupted(
        self, user_sub: str | None = None, limit: int = MAX_PAGE, offset: int = 0
    ) -> list[dict]:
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
            sql += " ORDER BY s.started LIMIT ? OFFSET ?"
            rows = c.execute(sql, (*params, limit, offset)).fetchall()
        return [
            {"run_id": r, "tool": t, "args": json.loads(x), "started": ts} for r, t, x, ts in rows
        ]

    def spend(self, days: int = 14, user_sub: str | None = None) -> list[dict]:
        # Days are the local ones here, and a Postgres server may be in another time zone: add up
        # quarters of an hour there, because every zone starts its days on one.
        sql = "SELECT CAST(ts AS BIGINT) / 900, SUM(cost_usd), COUNT(*) FROM llm_calls WHERE ts > ?"
        params: tuple[object, ...] = (time.time() - days * 86400,)
        if user_sub is not None:
            sql += " AND run_id IN (SELECT run_id FROM run_owners WHERE owner=?)"
            params += (user_sub,)
        rows: dict[str, tuple[float, int]] = {}
        with self.connect() as c:
            for quarter, cost, n in c.execute(sql + " GROUP BY 1", params):
                day = time.strftime("%Y-%m-%d", time.localtime(quarter * 900))
                sofar = rows.get(day, (0.0, 0))
                rows[day] = (sofar[0] + (cost or 0), sofar[1] + n)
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
        out = []
        for ln in lines:
            with suppress(ValueError):  # a crash can leave half a line
                entry = json.loads(ln)
                if isinstance(entry, dict):
                    out.append(entry)
        if user_sub is None:
            return out  # local/single-user mode: all entries
        return [e for e in out if e.get("sub") == user_sub]  # shared: only this owner's

    def _sweep(self, c: Any) -> None:
        """Now and then, look for runs whose process died; nothing else would notice them."""
        if time.monotonic() - self._swept > 15:
            self._swept = time.monotonic()
            Runtime(c).mark_stalled()

    def version(self, user_sub: str | None = None, db: Any = None) -> str:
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
                # Steps of finished runs do not change, and there can be very many of them.
                s = c.execute(
                    "SELECT COALESCE(MAX(s.started),0), COALESCE(MAX(s.finished),0) FROM steps s "
                    "WHERE s.run_id IN (SELECT r.id FROM runs2 r JOIN run_owners o "
                    "ON o.run_id=r.id WHERE o.owner=? AND r.status NOT IN (?,?))",
                    (user_sub, DONE, FAILED),
                ).fetchone()
        return f"{a[0]}:{a[1]}:{b[0]}:{b[1]}:{s[0]}:{s[1]}"

    # --- commands --------------------------------------------------------------------
    @staticmethod
    def _why_not_resumable(c: Any, rid: str, agent: str, status: str) -> str | None:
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
            run_info = rt.get(rid)
            if user_sub is not None and rt.owner(rid) != user_sub:
                raise PermissionError("this run belongs to another user")
            if why := self._why_not_resumable(c, rid, run_info.agent, run_info.status):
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


class DashboardHandler(GuardedHandler):
    """One request. `make_handler` binds it to an App."""

    server_version = "foreman"
    app: App
    port_ref: list[int]
    streams: threading.BoundedSemaphore
    _replied = False

    def _base_url(self) -> str:
        forwarded = (self.headers.get("X-Forwarded-Proto") or "").split(",")[0].strip()
        proto = "https" if forwarded.lower() == "https" else "http"
        host = self.headers.get("Host") or f"127.0.0.1:{self.port_ref[0]}"
        return f"{proto}://{host}"

    def _redirect_uri(self) -> str:
        """Configured callback wins (proxies see a different host); else derive it."""
        if self.app.oidc and self.app.oidc.redirect_uri:
            return self.app.oidc.redirect_uri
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
            location = self.app.begin_login(target, browser)
        except auth.AuthError as e:
            return self._json({"error": str(e)}, 502)
        self._redirect(
            location, cookie=self._set_cookie(auth.LOGIN_COOKIE, browser, auth.LOGIN_TTL)
        )

    def _send(self, code: int, body: bytes, ctype: str = "application/json") -> None:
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

    def _json(self, obj: object, code: int = 200) -> None:
        self._send(code, json.dumps(obj, default=str).encode())

    # --- dispatch ----------------------------------------------------------------
    def send_response(self, code: int, message: str | None = None) -> None:
        self._replied = True
        super().send_response(code, message)

    def do_GET(self) -> None:
        self._answer(self._get)

    def do_POST(self) -> None:
        self._answer(self._post)

    def _answer(self, route: Callable[[], None]) -> None:
        """Whatever goes wrong, the page gets a reply it can show instead of a closed
        connection. Details stay in the terminal."""
        if not self._host_ok():
            self._drain()
            return self._json({"error": "bad host"}, 421)
        try:
            route()
        except OSError:
            raise  # the client went away or fell silent
        except _Refused as e:
            self._drain()
            self._json({"error": str(e)}, e.code)
        except Exception as e:  # noqa: BLE001 - see above
            sys.stderr.write(f"[foreman] {self.command} failed: {type(e).__name__}: {e}\n")
            if self._replied:
                return
            if isinstance(e, sqlite3.OperationalError):
                # a long-running write outlasted the busy timeout
                self._json({"error": "database busy or unavailable, try again"}, 503)
            else:
                self._json({"error": "internal error; see the terminal of `foreman serve`"}, 500)

    # --- GET ---------------------------------------------------------------------
    def _get(self) -> None:
        u = urlparse(self.path)
        query = parse_qs(u.query)
        if u.path.startswith("/api/"):
            return self._get_api(u.path[5:], query)
        page = self.PAGES.get(u.path)
        if page is None:
            raise _Refused(404, "not found")
        page(self, query)

    def _healthz(self, query: dict) -> None:  # liveness only: no data, no token
        self._send(200, b"ok", "text/plain")

    def _css(self, query: dict) -> None:
        self._send_file("dashboard.css", "text/css")

    def _js(self, query: dict) -> None:
        self._send_file("dashboard.js", "application/javascript")

    def _login_page(self, query: dict) -> None:
        self._need_oidc()
        self._login(moved="moved" in query)

    def _callback(self, query: dict) -> None:
        self._need_oidc()
        if (query.get("error") or [""])[0]:
            raise _Refused(400, query["error"][0])
        try:
            sid, _csrf, ttl, _user = self.app.finish_login(
                (query.get("code") or [""])[0],
                (query.get("state") or [""])[0],
                self._redirect_uri(),
                _cookie(self.headers, auth.LOGIN_COOKIE),
            )
        except auth.AuthError as e:
            raise _Refused(400, str(e)) from e
        self._redirect("/", cookie=self._set_cookie(auth.SESSION_COOKIE, sid, ttl))

    def _need_oidc(self) -> None:
        if not self.app.oidc:
            raise _Refused(404, "OIDC is not configured")

    def _index(self, query: dict) -> None:
        if self.app.oidc:
            sess = self.app.session_info(self.headers)
            if not sess:
                return self._redirect("/auth/login")
            token = sess["csrf"]
        else:
            token = self.app.token
        html = STATIC.read_text(encoding="utf-8").replace("__TOKEN__", token)
        self._send(200, html.encode(), "text/html; charset=utf-8")

    def _get_api(self, name: str, query: dict) -> None:
        principal = self.app.principal(self.headers, query)
        if not principal:
            raise _Refused(403, "bad token")
        if name == "me":
            return self._json(_me(principal))
        if auth.READ not in principal["scopes"]:
            raise _Refused(403, "read scope required")
        user_sub = _sub(principal)
        if name == "tokens":
            return self._json(self.app.list_tokens(_signed_in(principal)))
        if name == "stream":
            return self._stream(user_sub)
        if name.startswith("runs/"):
            found = self.app.run(name[5:], user_sub)
            if not found:
                raise _Refused(404, "no such run")
            return self._json(found)
        read = self.READS.get(name)
        if read is None:
            raise _Refused(404, "not found")
        self._json(read(self.app, user_sub, query))

    PAGES: ClassVar[dict[str, Callable]] = {
        "/": _index,
        "/healthz": _healthz,
        "/static/dashboard.css": _css,
        "/static/dashboard.js": _js,
        "/auth/login": _login_page,
        "/auth/callback": _callback,
    }
    READS: ClassVar[dict[str, Callable]] = {
        "summary": lambda app, sub, query: app.summary(sub),
        "runs": lambda app, sub, query: app.runs(_number(query, "n", 50, 1), sub),
        "approvals": lambda app, sub, query: app.approvals(sub, **_page(query)),
        "interrupted": lambda app, sub, query: app.interrupted(sub, **_page(query)),
        "spend": lambda app, sub, query: app.spend(user_sub=sub),
        "evals": lambda app, sub, query: app.eval_history(user_sub=sub),
    }

    # --- POST --------------------------------------------------------------------
    def _post(self) -> None:
        path = urlparse(self.path).path
        if path == "/auth/logout":
            self._drain()
            self.app.logout(self.headers)
            gone = f"{auth.SESSION_COOKIE}=; Max-Age=0; Path=/; HttpOnly; SameSite=Lax"
            return self._redirect("/", cookie=gone)
        if not path.startswith("/api/"):
            raise _Refused(404, "not found")
        principal = self.app.principal(self.headers, {}, write=True)
        if not principal:
            raise _Refused(403, "bad token")
        if auth.APPROVE not in principal["scopes"]:
            raise _Refused(403, "approve scope required")
        body = self._body()
        match path.split("/")[2:]:
            case ["tokens"]:
                self._create_token(principal, body)
            case ["tokens", token_id, "revoke"]:
                if not self.app.revoke_token(token_id, _signed_in(principal)):
                    raise _Refused(404, "no such token")
                self._json({"revoked": token_id})
            case ["runs", rid, "resume"]:
                self._command(lambda sub: self.app.resume(rid, sub), principal)
            case ["interrupted", *_, rid]:
                answer = body.get("answer")
                if answer not in ("yes", "no", "retry"):
                    raise _Refused(400, "answer must be yes, no or retry")
                self._command(lambda sub: self.app.settle(rid, answer, sub), principal)
            case ["approvals", *_, approval_id]:
                approve = body.get("approve")
                if not isinstance(approve, bool):
                    # bool("false") is True: never guess when the answer lets a write through
                    raise _Refused(400, "approve must be true or false")
                self._command(
                    lambda sub: self.app.decide(int(approval_id), approve, sub), principal
                )
            case _:
                raise _Refused(404, "not found")

    def _body(self) -> dict:
        if (self.headers.get("Content-Type") or "").split(";")[0] != "application/json":
            raise _Refused(415, "json only")
        try:
            length = max(0, min(int(self.headers.get("Content-Length") or 0), 10_000))
            raw = self.rfile.read(length)
            self._read = len(raw)
            body = json.loads(raw or b"{}")
        except ValueError as e:  # bad length, bad UTF-8 or bad JSON
            raise _Refused(400, "bad json") from e
        if not isinstance(body, dict):
            raise _Refused(400, "expected a JSON object")
        return body

    def _create_token(self, principal: dict, body: dict) -> None:
        sub = _signed_in(principal)
        try:
            name, scopes, ttl = _token_request(body)
        except ValueError as e:
            raise _Refused(400, str(e)) from e
        value, rec = self.app.create_token(sub, name, scopes, ttl)
        self._json({"token": value, **_token_view(rec)})

    def _command(self, act: Callable[[str | None], str], principal: dict) -> None:
        """Do what the user decided about a run; it then continues in the background."""
        try:
            rid = act(_sub(principal))
        except PermissionError as e:
            raise _Refused(403, str(e)) from e
        except (LookupError, ValueError) as e:  # unknown, or settled already
            raise _Refused(409, str(e)) from e
        self._json({"run_id": rid, "resuming": True})

    # --- live updates ------------------------------------------------------------
    def _stream(self, user_sub: str | None = None) -> None:
        if not self.streams.acquire(blocking=False):
            raise _Refused(503, "too many open pages, close one and reload")
        try:
            self._send_events(user_sub)
        finally:
            self.streams.release()

    def _send_events(self, user_sub: str | None) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        last = None
        # Connecting to Postgres every second is slow. A SQLite file must not stay open:
        # Windows could not delete it.
        db = connect_db(self.app.db_path) if is_pg_url(self.app.db_path) else None
        try:
            for _ in range(3600):  # reconnects after an hour; EventSource retries
                v = self.app.version(user_sub, db)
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


class _Refused(Exception):
    """Ends a request with this status and message."""

    def __init__(self, code: int, message: str) -> None:
        super().__init__(message)
        self.code = code


def _signed_in(principal: dict) -> str:
    sub = _sub(principal)
    if principal["kind"] != "session" or sub is None:
        raise _Refused(403, "sign in to manage API tokens")
    return sub


def _number(query: dict, name: str, default: int, low: int, high: int = MAX_PAGE) -> int:
    try:
        return whole_number((query.get(name) or [default])[0], name, low, high)
    except ValueError as e:
        raise _Refused(400, f"{name} must be a number") from e


def _page(query: dict) -> dict[str, int]:
    return {
        "limit": _number(query, "n", MAX_PAGE, 1),
        "offset": _number(query, "offset", 0, 0, 2**31),
    }


def make_handler(app: App, port_ref: list[int]) -> type[DashboardHandler]:
    bound = {
        "app": app,
        "port_ref": port_ref,
        "streams": threading.BoundedSemaphore(web.MAX_STREAMS),
    }
    return type("Handler", (DashboardHandler,), bound)


def _cookie(headers: Message, name: str) -> str:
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


def _token_view(rec: auth.TokenRecord) -> dict:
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
    httpd = web.LocalServer((bind, port), make_handler(app, port_ref))
    port_ref[0] = httpd.server_address[1]  # supports port=0 in tests
    return httpd
