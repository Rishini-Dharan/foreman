"""A public page may not show, or make the browser request, a page of the local network."""

import pytest

pytest.importorskip("playwright")

from test_browser_redirects import site  # noqa: E402, F401 - fixture

from foreman.connectors import browser  # noqa: E402


def test_a_frame_from_a_private_address_is_not_requested(site, monkeypatch):  # noqa: F811
    port, hits = site
    real = browser._assert_safe_browse_url

    def as_if_the_site_were_public(url):
        if not url.startswith(f"http://127.0.0.1:{port}/"):
            real(url)

    monkeypatch.setattr(browser, "_assert_safe_browse_url", as_if_the_site_were_public)
    out = browser.BrowserConnector().text(f"http://127.0.0.1:{port}/frame")
    assert "main page" in out and hits == ["127.0.0.1/frame"]
