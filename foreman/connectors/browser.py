"""Headless browser via Playwright (optional: pip install foreman-ai[browser]
&& playwright install chromium).

Read-only tools: page text, links, screenshot. Lets the agent check dashboards,
docs pages, or a deployed app ("is my Render service up and what does /health say?").
"""

from __future__ import annotations

import importlib.util
from datetime import datetime
from uuid import uuid4

from ..config import home
from ..events import Event, Tool


class BrowserConnector:
    name = "browser"

    def available(self) -> tuple[bool, str]:
        ok = importlib.util.find_spec("playwright") is not None
        return ok, "" if ok else "pip install 'foreman-ai[browser]' && playwright install chromium"

    def collect(self, since: datetime) -> list[Event]:
        return []

    def _with_page(self, url: str, fn):
        if not url.startswith(("http://", "https://")):
            raise ValueError("only http(s) URLs")
        from playwright.sync_api import sync_playwright

        with sync_playwright() as pw:
            browser = pw.chromium.launch()
            try:
                page = browser.new_page()
                resp = page.goto(url, wait_until="domcontentloaded", timeout=30000)
                return fn(page, resp)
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
        self._with_page(url, lambda page, resp: page.screenshot(path=str(out), full_page=True))
        return f"saved {out}"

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
