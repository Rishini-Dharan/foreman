"""Headless browser via Playwright (optional: pip install foreman-ai[browser]
&& playwright install chromium).

Read-only tools: page text, links, screenshot. Lets the agent check dashboards,
docs pages, or a deployed app ("is my Render service up and what does /health say?").
"""

from __future__ import annotations

import contextlib
import importlib.util
import ipaddress
import socket
from collections.abc import Callable
from datetime import datetime
from typing import Any
from urllib.parse import urlsplit
from uuid import uuid4

from ..config import home
from ..events import Event, Tool
from ..shaping import clip

_BLOCKED_HOSTS = {"localhost", "metadata.google.internal", "metadata"}
# Not `is_private`, but not the public internet either: carrier NAT and benchmarking.
_BLOCKED_NETS = [ipaddress.ip_network(n) for n in ("100.64.0.0/10", "198.18.0.0/15")]


_Address = ipaddress.IPv4Address | ipaddress.IPv6Address


def _resolve(host: str) -> list[_Address]:
    try:
        found = socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)
    except (OSError, UnicodeError):
        return []  # the browser will not find it either, and says so
    return [ipaddress.ip_address(str(entry[4][0]).partition("%")[0]) for entry in found]


def _assert_public(host: str, ip: _Address) -> None:
    if not ip.is_global or ip.is_multicast or any(ip in net for net in _BLOCKED_NETS):
        raise ValueError(f"blocked browse IP: {host}")


def _assert_safe_browse_url(url: str) -> None:
    """Refuse local and private addresses, and names that resolve to one."""
    if not isinstance(url, str) or not url.startswith(("http://", "https://")):
        raise ValueError("only http(s) URLs")
    host = (urlsplit(url).hostname or "").lower().removesuffix(".")
    if not host:
        raise ValueError("URL host is required")
    if host in _BLOCKED_HOSTS or host.endswith((".localhost", ".local")):
        raise ValueError(f"blocked browse host: {host}")
    ip: _Address | None
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        try:  # browsers also read 2130706433, 0x7f.1 and 127.1 as 127.0.0.1
            ip = ipaddress.IPv4Address(socket.inet_aton(host))
        except (OSError, UnicodeError):
            ip = None  # a host name
    for found in _resolve(host) if ip is None else [ip]:
        _assert_public(host, found)


def _is_safe(url: str) -> bool:
    if not url.startswith(("http://", "https://")):
        return True  # about:, data: and blob: frames open no connection
    try:
        _assert_safe_browse_url(url)
    except ValueError:
        return False
    return True


def _site(url: str) -> str:
    return (urlsplit(url).hostname or "").removeprefix("www.")


class BrowserConnector:
    name = "browser"

    def available(self) -> tuple[bool, str]:
        ok = importlib.util.find_spec("playwright") is not None
        return ok, "" if ok else "pip install 'foreman-ai[browser]' && playwright install chromium"

    def collect(self, since: datetime) -> list[Event]:
        return []

    def _with_page(self, url: str, fn: Callable[..., Any]) -> str:
        """Open `url` and return fn(page, response).

        The user approved one site, so a redirect to another one is reported, not followed.
        """
        if not url.startswith(("http://", "https://")):
            raise ValueError("only http(s) URLs")
        from playwright.sync_api import Error, sync_playwright

        elsewhere: list[str] = []
        guarded = _is_safe(url)  # then nothing the page loads may be a private address
        known: dict[str, bool] = {}  # by host, so a page with many images resolves it once

        def allowed(target: str) -> bool:
            if not guarded:
                return True
            web = target.replace("ws", "http", 1) if target.startswith("ws") else target
            host = urlsplit(web).netloc
            if host not in known:
                known[host] = _is_safe(web)
            return known[host]

        with sync_playwright() as pw:
            browser = pw.chromium.launch()
            try:
                page = browser.new_page(service_workers="block")

                def from_popup(request: Any) -> bool:
                    try:
                        return request.frame.page != page
                    except Error:  # the first request of a popup comes before its frame exists
                        return True

                def on_route(route: Any) -> None:
                    """Every frame, worker and popup; the main page itself is handled below.

                    Popups load nothing: the check for redirects below sees only this page,
                    and no tool reads a popup."""
                    with contextlib.suppress(Error):  # the page may be closing
                        if allowed(route.request.url) and not from_popup(route.request):
                            route.continue_()
                        else:
                            route.abort("addressunreachable")

                def on_socket(ws: Any) -> None:
                    if allowed(ws.url):
                        ws.connect_to_server()
                    else:
                        ws.close()

                if guarded:
                    page.context.route("**/*", on_route)
                    page.context.route_web_socket(lambda _url: True, on_socket)
                # Routes miss redirects; these events come before every hop is sent.
                cdp = page.context.new_cdp_session(page)
                main = cdp.send("Page.getFrameTree")["frameTree"]["frame"]["id"]

                def on_request(event: dict) -> None:
                    target, rid = event["request"]["url"], event["requestId"]
                    with contextlib.suppress(Error):  # the page may be closing
                        document = event["resourceType"] == "Document"
                        if document and event["frameId"] == main and _site(target) != _site(url):
                            elsewhere.append(target)
                            cdp.send(
                                "Fetch.failRequest",
                                {"requestId": rid, "errorReason": "BlockedByClient"},
                            )
                        elif not allowed(target):
                            cdp.send(
                                "Fetch.failRequest",
                                {"requestId": rid, "errorReason": "AddressUnreachable"},
                            )
                        else:
                            cdp.send("Fetch.continueRequest", {"requestId": rid})

                cdp.on("Fetch.requestPaused", on_request)
                cdp.send(
                    "Fetch.enable", {"patterns": [{} if guarded else {"resourceType": "Document"}]}
                )
                try:
                    out = fn(page, page.goto(url, wait_until="domcontentloaded", timeout=30000))
                except Error:
                    if not elsewhere:
                        raise
                if elsewhere:
                    return (
                        f"This page redirects to another site, which was not opened: "
                        f"{elsewhere[0][:2000]}\nTo open it, call the tool with that URL."
                    )
                return out
            finally:
                browser.close()

    def text(self, url: str) -> str:
        return self._with_page(
            url,
            lambda page, resp: (
                f"HTTP {resp.status if resp else '?'} | {page.title()}\n\n"
                + clip(page.inner_text("body"), 10000)
            ),
        )

    def links(self, url: str) -> str:
        return self._with_page(
            url,
            lambda page, resp: "\n".join(
                page.eval_on_selector_all(
                    "a[href]",
                    "els => els.slice(0,80).map(e => "
                    "(e.innerText.trim().slice(0,60)) + ' -> ' + e.href)",
                )
            ),
        )

    def screenshot(self, url: str) -> str:
        out = home() / "screenshots" / f"{datetime.now():%Y%m%d-%H%M%S}-{uuid4().hex[:6]}.png"
        out.parent.mkdir(parents=True, exist_ok=True)

        def shoot(page: Any, resp: Any) -> str:
            page.screenshot(path=str(out), full_page=True)
            return ""

        return self._with_page(url, shoot) or f"saved {out}"

    def _guarded(self, fn: Callable[[str], str]) -> Callable[[str], str]:
        def run(url: str) -> str:
            _assert_safe_browse_url(url)
            return fn(url)

        return run

    def tools(self) -> list[Tool]:
        u = {"type": "object", "properties": {"url": {"type": "string"}}, "required": ["url"]}
        return [
            Tool(
                "browse_text",
                "Open a URL in a headless browser; return status, title, visible text.",
                u,
                self._guarded(self.text),
                egress="url",
            ),
            Tool(
                "browse_links",
                "List links on a page.",
                u,
                self._guarded(self.links),
                egress="url",
            ),
            Tool(
                "browse_screenshot",
                "Full-page screenshot saved locally; returns the path.",
                u,
                self._guarded(self.screenshot),
                egress="url",
            ),
        ]
