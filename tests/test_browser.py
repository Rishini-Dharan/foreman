"""Integration: real headless Chromium against a local HTTP server."""

import http.server
import threading

import pytest

pytest.importorskip("playwright")

from foreman.connectors.browser import BrowserConnector  # noqa: E402

PAGE = b"""<html><head><title>Health</title></head>
<body><h1>status: ok</h1><a href="/docs">API docs</a></body></html>"""


class Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.end_headers()
        self.wfile.write(PAGE)

    def log_message(self, *a):
        pass


@pytest.fixture(scope="module")
def url():
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_address[1]}/"
    srv.shutdown()
    srv.server_close()


def test_browse_text(url):
    out = BrowserConnector().text(url)
    assert out.startswith("HTTP 200 | Health") and "status: ok" in out


def test_browse_links(url):
    assert "API docs -> " + url + "docs" in BrowserConnector().links(url)


def test_screenshot(url, tmp_path, monkeypatch):
    monkeypatch.setenv("FOREMAN_HOME", str(tmp_path))
    out = BrowserConnector().screenshot(url)
    shots = list((tmp_path / "screenshots").glob("*.png"))
    assert len(shots) == 1 and shots[0].stat().st_size > 1000 and "saved" in out


def test_rejects_non_http():
    with pytest.raises(ValueError, match="only http"):
        BrowserConnector().text("file:///C:/Windows/win.ini")
