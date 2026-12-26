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


@pytest.fixture
def busy_site():
    """A page that asks for things on another name of this machine in every way it can."""
    import http.server
    import threading

    hits = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            host, port = self.headers["Host"].split(":")
            hits.append(host + self.path)
            other = f"http://localhost:{port}"
            page = (
                f"<img src='{other}/img'><img src='/hop'><img src='/own'>"
                f"<script>fetch('{other}/fetch', {{mode: 'no-cors'}}).catch(() => 0);"
                f"window.open('{other}/popup');"
                f"new WebSocket('ws://localhost:{port}/socket');</script>main page"
            )
            hop = self.path == "/hop"
            body = page.encode() if self.path == "/page" else b""
            self.send_response(302 if hop else 200)
            if hop:
                self.send_header("Location", f"{other}/hopped")
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield srv.server_address[1], hits
    srv.shutdown()
    srv.server_close()


def test_a_public_page_cannot_request_private_addresses(busy_site, monkeypatch):
    port, hits = busy_site
    real = browser._assert_safe_browse_url

    def as_if_the_site_were_public(url):
        if not url.startswith(f"http://127.0.0.1:{port}/"):
            real(url)

    monkeypatch.setattr(browser, "_assert_safe_browse_url", as_if_the_site_were_public)

    def look(page, resp):
        page.wait_for_timeout(1000)
        return page.inner_text("body")

    out = browser.BrowserConnector()._with_page(f"http://127.0.0.1:{port}/page", look)
    assert "main page" in out and "127.0.0.1/own" in hits
    assert not [h for h in hits if h.startswith("localhost")]
