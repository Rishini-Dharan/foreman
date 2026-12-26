"""`foreman demo --public`: the keyless demo as a website.

One shared sandbox would be used up by the first visitor who clicks Approve, so each
visitor gets a private copy, found by a random cookie. Everything else is the ordinary
dashboard: the Host allowlist (set FOREMAN_ALLOWED_HOSTS to the public name), the token in
the page and the content security policy stay on.

Visitors can only decide what the seeded runs asked for. Nothing they type reaches a tool,
and the demo's tools are stand-ins that send nothing. Sandboxes, and open event streams,
are limited; the least recently used sandbox is deleted first.
"""

from __future__ import annotations

import shutil
import sys
import threading
import time
from collections import OrderedDict
from http.server import ThreadingHTTPServer
from pathlib import Path
from secrets import token_urlsafe
from typing import Any
from urllib.parse import parse_qs, urlparse

from . import demo
from .dashboard import App, _cookie, make_handler

COOKIE = "foreman_demo"
COOKIE_TTL = 86400
TEMPLATE_TTL = 6 * 3600  # the sample runs carry times such as "2h ago"
NOTICE = (
    '<p class="notice">Live demo with sample data and a scripted model. This copy is yours '
    'alone and nothing is sent anywhere. <a href="/?reset=1">Start over</a> · '
    '<a href="https://github.com/Rishini-Dharan/foreman">Source code</a></p>'
)


class Sandboxes:
    """Private demo copies by cookie value, least recently used first."""

    def __init__(self, home: Path, limit: int) -> None:
        demo._safe_demo_home(home)
        if home.exists():
            demo._rmtree(home)
        home.mkdir(parents=True)
        (home / demo._DEMO_MARKER).write_text("foreman demo sandbox\n", encoding="utf-8")
        self.home, self.limit = home, limit
        self._apps: OrderedDict[str, App] = OrderedDict()
        self._lock = threading.Lock()
        self._made, self._built = 0, 0.0
        self._refresh_template()

    def __len__(self) -> int:
        return len(self._apps)

    def _refresh_template(self) -> None:
        if not self._built or time.monotonic() - self._built > TEMPLATE_TTL:
            demo.build(self.home / "template")
            self._built = time.monotonic()

    def get(self, key: str) -> App | None:
        with self._lock:
            app = self._apps.get(key)
            if app:
                self._apps.move_to_end(key)
            return app

    def drop(self, key: str) -> None:
        with self._lock:
            app = self._apps.pop(key, None)
        if app:
            shutil.rmtree(app.home, ignore_errors=True)

    def create(self) -> tuple[str, App]:
        with self._lock:
            while len(self._apps) >= self.limit:
                _, old = self._apps.popitem(last=False)
                shutil.rmtree(old.home, ignore_errors=True)
            self._refresh_template()
            self._made += 1
            home = self.home / f"visitor-{self._made}"
            shutil.copytree(
                self.home / "template", home, ignore=shutil.ignore_patterns("workspace")
            )
            key = token_urlsafe(32)
            app = App(home / "foreman.db", home, lambda rid: _resume(home, rid))
            self._apps[key] = app
            return key, app


def _resume(home: Path, rid: str) -> None:
    try:
        demo.resume(home, rid)
    except Exception as exc:  # noqa: BLE001 - e.g. the sandbox was removed; keep serving
        sys.stderr.write(f"[foreman] demo run {rid} failed: {exc}\n")


class _CurrentApp(threading.local):
    """Stands in for the dashboard's single App: the one this request's cookie names."""

    app: App | None = None

    def __getattr__(self, name: str) -> Any:
        return getattr(self.app, name)


class PublicDemo(ThreadingHTTPServer):
    daemon_threads = True
    sandboxes: Sandboxes


def serve(
    home: Path,
    port: int = 8765,
    bind: str = "127.0.0.1",
    max_sandboxes: int = 100,
    max_streams: int = 50,
) -> PublicDemo:
    sandboxes = Sandboxes(home, max_sandboxes)
    streams = threading.BoundedSemaphore(max_streams)
    current: Any = _CurrentApp()
    port_ref = [port]

    class Handler(make_handler(current, port_ref)):  # type: ignore[misc]
        timeout = 30  # drop a client that connects and sends nothing
        new_cookie = ""

        def _public(self) -> bool:
            """Paths that need no sandbox."""
            path = urlparse(self.path).path
            return path == "/healthz" or path.startswith("/static/")

        def do_GET(self) -> None:
            if self._public() or not self._host_ok():
                return super().do_GET()
            u = urlparse(self.path)
            key = _cookie(self.headers, COOKIE)
            if u.path == "/" and "reset" in parse_qs(u.query):
                sandboxes.drop(key)
                return self._redirect("/")
            current.app = sandboxes.get(key)
            if current.app is None:
                if u.path != "/":
                    return self._json({"error": "open the demo page first"}, 403)
                key, current.app = sandboxes.create()
                self.new_cookie = self._set_cookie(COOKIE, key, COOKIE_TTL)
            return super().do_GET()

        def do_POST(self) -> None:
            if self._host_ok():
                current.app = sandboxes.get(_cookie(self.headers, COOKIE))
                if current.app is None:
                    return self._json({"error": "open the demo page first"}, 403)
            return super().do_POST()

        def _send(self, code: int, body: bytes, ctype: str = "application/json") -> None:
            if ctype.startswith("text/html"):
                body = body.replace(b"</header>", b"</header>\n" + NOTICE.encode(), 1)
            super()._send(code, body, ctype)

        def end_headers(self) -> None:
            if self.new_cookie:
                self.send_header("Set-Cookie", self.new_cookie)
                self.new_cookie = ""
            super().end_headers()

        def _stream(self, user_sub: str | None = None) -> None:
            if not streams.acquire(blocking=False):
                return self._json({"error": "too many open pages, try again later"}, 503)
            try:
                super()._stream(user_sub)
            finally:
                streams.release()

    httpd = PublicDemo((bind, port), Handler)
    httpd.sandboxes = sandboxes
    port_ref[0] = httpd.server_address[1]
    return httpd
