"""Approval covers one site, so a page may not send the browser on to another one."""

import http.server
import threading

import pytest

pytest.importorskip("playwright")

from foreman.connectors.browser import BrowserConnector  # noqa: E402


@pytest.fixture
def site():
    hits = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            host, port = self.headers["Host"].split(":")
            hits.append(host + self.path)
            other = f"http://localhost:{port}/leak?q=secret"
            moved = {
                "/same": "/ok",
                "/away": other,
                "/two-hops": "/away",
                "/www": f"http://www.localhost:{port}/ok",
            }.get(self.path)
            pages = {
                "/js": f"<script>location = '{other}'</script>old page",
                "/meta": f"<meta http-equiv=refresh content='0;url={other}'>old page",
                "/frame": f"<iframe src='{other}'></iframe>main page",
            }
            body = b"" if moved else pages.get(self.path, "<title>T</title>fine").encode()
            self.send_response(302 if moved else 200)
            if moved:
                self.send_header("Location", moved)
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


@pytest.mark.parametrize("path", ["/away", "/two-hops", "/js"])
def test_a_redirect_to_another_site_is_reported_not_followed(site, path):
    port, hits = site
    out = BrowserConnector().text(f"http://127.0.0.1:{port}{path}")
    assert f"http://localhost:{port}/leak?q=secret" in out and "not opened" in out
    assert not any("leak" in h for h in hits)


def test_a_refresh_tag_never_reaches_the_other_site(site):
    port, hits = site
    BrowserConnector().text(f"http://127.0.0.1:{port}/meta")
    assert not any("leak" in h for h in hits)


def test_no_screenshot_is_reported_for_a_blocked_page(site, tmp_path, monkeypatch):
    monkeypatch.setenv("FOREMAN_HOME", str(tmp_path))
    out = BrowserConnector().screenshot(f"http://127.0.0.1:{site[0]}/away")
    assert "not opened" in out and "saved" not in out
    assert "not opened" in BrowserConnector().links(f"http://127.0.0.1:{site[0]}/away")


def test_redirects_within_a_site_still_work(site):
    port, hits = site
    assert "fine" in BrowserConnector().text(f"http://127.0.0.1:{port}/same")
    assert "fine" in BrowserConnector().text(
        f"http://localhost:{port}/www"
    )  # www. is the same site
    assert "www.localhost/ok" in hits


def test_embedded_frames_do_not_block_the_page(site):
    assert "main page" in BrowserConnector().text(f"http://127.0.0.1:{site[0]}/frame")


def test_other_browser_errors_are_still_raised():
    with pytest.raises(Exception, match="ERR_"):
        BrowserConnector().text("http://127.0.0.1:9/")
