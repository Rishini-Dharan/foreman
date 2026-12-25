"""A failed approval must stay visible when the dashboard redraws itself."""

import sqlite3
import threading
import time

import pytest

from foreman import dashboard
from foreman.runtime import Runtime


@pytest.mark.parametrize("redraw", ["after the error", "while deciding"])
def test_a_redraw_keeps_the_approval_error(tmp_path, redraw):
    sync_api = pytest.importorskip("playwright.sync_api")
    app = dashboard.App(tmp_path / "f.db", tmp_path)

    def add_run():  # any new run makes the page redraw
        with app.connect() as c:
            Runtime(c).create("ask", "another")

    with app.connect() as c:
        rt = Runtime(c)
        rt.execute(rt.create("ask", "q"), lambda ctx: str(ctx.approval("gh_pr_comment", {})))

    redrawn = threading.Event()

    def busy(*args):
        if redraw == "while deciding":
            add_run()
            redrawn.wait(10)
        raise sqlite3.OperationalError("locked")

    app.decide = busy
    httpd = dashboard.serve(app, 0)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    try:
        with sync_api.sync_playwright() as pw:
            browser = pw.chromium.launch()
            page = browser.new_page()
            page.goto(f"http://127.0.0.1:{httpd.server_address[1]}/")
            page.get_by_role("button", name="Approve").wait_for()
            time.sleep(1.5)  # let the redraw that follows every page load finish
            page.evaluate("document.querySelector('.appr').dataset.old = '1'")
            page.get_by_role("button", name="Approve").click()
            if redraw == "after the error":
                page.get_by_role("alert").wait_for(timeout=5000)
                add_run()
            page.locator(".appr[data-old]").wait_for(state="detached", timeout=10000)
            redrawn.set()
            page.get_by_role("alert").wait_for(timeout=5000)
            assert "database busy" in page.get_by_role("alert").inner_text()
            assert page.get_by_role("button", name="Approve").is_enabled()
            browser.close()
    finally:
        redrawn.set()
        httpd.shutdown()
        httpd.server_close()
