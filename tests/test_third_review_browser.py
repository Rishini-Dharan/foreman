"""A popup may not reach a private address through a redirect either."""

import http.server
import threading

import pytest

pytest.importorskip("playwright")

from foreman.connectors import browser  # noqa: E402

PAGES = {
    "/page": b"<script>window.open('/pophop'); window.open('/popsub'); new Worker('/w.js');"
    b"</script><iframe src='/framehop'></iframe>main page",
    "/popsub": b"<img src='/imghop'>",
    "/w.js": b"fetch('/workhop', {mode: 'no-cors'}).catch(() => 0); fetch('/workown')",
}


@pytest.fixture
def site():
    hits = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            host, port = self.headers["Host"].split(":")
            hits.append(host + self.path)
            body = PAGES.get(self.path, b"")
            hop = self.path.endswith("hop") and host == "127.0.0.1"
            self.send_response(302 if hop else 200)
            if hop:
                self.send_header("Location", f"http://localhost:{port}{self.path}")
            kind = "text/javascript" if self.path.endswith(".js") else "text/html"
            self.send_header("Content-Type", kind)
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


def test_a_popup_cannot_be_redirected_to_a_private_address(site, monkeypatch):
    port, hits = site
    real = browser._assert_safe_browse_url

    def as_if_the_site_were_public(url):
        if not url.startswith(f"http://127.0.0.1:{port}/"):
            real(url)

    monkeypatch.setattr(browser, "_assert_safe_browse_url", as_if_the_site_were_public)

    def look(page, resp):
        page.wait_for_timeout(2000)
        return page.inner_text("body")

    out = browser.BrowserConnector()._with_page(f"http://127.0.0.1:{port}/page", look)
    assert "main page" in out
    assert "127.0.0.1/workown" in hits and "127.0.0.1/framehop" in hits  # the page itself works
    assert not [h for h in hits if h.startswith("localhost")]
