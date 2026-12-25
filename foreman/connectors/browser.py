"""Headless browser via Playwright (optional: pip install foreman-ai[browser]
&& playwright install chromium).

Read-only tools: page text, links, screenshot. Lets the agent check dashboards,
docs pages, or a deployed app ("is my Render service up and what does /health say?").
"""

from __future__ import annotations

import contextlib
import importlib.util
from datetime import datetime
from urllib.parse import urlsplit
from uuid import uuid4

from ..config import home
from ..events import Event, Tool


def _site(url: str) -> str:
    return (urlsplit(url).hostname or "").removeprefix("www.")


class BrowserConnector:
    name = "browser"

    def available(self) -> tuple[bool, str]:
        ok = importlib.util.find_spec("playwright") is not None
        return ok, "" if ok else "pip install 'foreman-ai[browser]' && playwright install chromium"

    def collect(self, since: datetime) -> list[Event]:
        return []

    def _with_page(self, url: str, fn) -> str:
        """Open `url` and return fn(page, response).

        The user approved one site, so a redirect to another one is reported, not followed.
        """
        if not url.startswith(("http://", "https://")):
            raise ValueError("only http(s) URLs")
        from playwright.sync_api import Error, sync_playwright

        elsewhere: list[str] = []

        with sync_playwright() as pw:
            browser = pw.chromium.launch()
            try:
                page = browser.new_page()
                # page.route() misses redirects; these events come before every hop is sent.
                cdp = page.context.new_cdp_session(page)
                main = cdp.send("Page.getFrameTree")["frameTree"]["frame"]["id"]

                def on_request(event: dict) -> None:
                    target, rid = event["request"]["url"], event["requestId"]
                    with contextlib.suppress(Error):  # the page may be closing
                        if event["frameId"] == main and _site(target) != _site(url):
                            elsewhere.append(target)
                            cdp.send(
                                "Fetch.failRequest",
                                {"requestId": rid, "errorReason": "BlockedByClient"},
                            )
                        else:
                            cdp.send("Fetch.continueRequest", {"requestId": rid})

                cdp.on("Fetch.requestPaused", on_request)
                cdp.send("Fetch.enable", {"patterns": [{"resourceType": "Document"}]})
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
                + page.inner_text("body")[:10000]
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

        def shoot(page, resp) -> str:
            page.screenshot(path=str(out), full_page=True)
            return ""

        return self._with_page(url, shoot) or f"saved {out}"

    def tools(self) -> list[Tool]:
        u = {"type": "object", "properties": {"url": {"type": "string"}}, "required": ["url"]}
        return [
            Tool(
                "browse_text",
                "Open a URL in a headless browser; return status, title, visible text.",
                u,
                self.text,
                egress="url",
            ),
            Tool("browse_links", "List links on a page.", u, self.links, egress="url"),
            Tool(
                "browse_screenshot",
                "Full-page screenshot saved locally; returns the path.",
                u,
                self.screenshot,
                egress="url",
            ),
        ]
