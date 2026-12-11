import os
import socket
import sqlite3
import subprocess
import sys
import time
import urllib.request

import pytest

from foreman import demo
from foreman.runtime import Runtime


def test_build_seeds_through_real_code_paths(tmp_path):
    paths = demo.build(tmp_path / "home")
    db = sqlite3.connect(paths["home"] / "foreman.db")
    try:
        rt = Runtime(db)
        agents = {r.agent for r in rt.list(50)}
        assert {"ask", "mcp_tool", "plan", "ci_doctor", "ticket_writer", "standup"} <= agents
        tools = {t for _, _, t, _, _ in rt.pending_approvals()}
        assert tools == {"jira_create_issue", "kb_save"}
        ask = next(r for r in rt.list(50) if r.agent == "ask" and r.status == "done")
        assert "Sources: snippets/redis-timeouts.md" in ask.output
        assert db.execute("SELECT COUNT(*) FROM llm_calls").fetchone()[0] > 50
        assert db.execute("SELECT COUNT(*) FROM mem_chunks").fetchone()[0] >= 3
    finally:
        db.close()
    assert (paths["repo"] / ".git").exists() and (paths["home"] / "config.toml").exists()


def test_demo_refuses_real_home(monkeypatch, capsys):
    from pathlib import Path

    from foreman import cli

    assert cli.main(["demo", "--home", str(Path.home() / ".foreman"), "--no-serve"]) == 2
    assert "refusing" in capsys.readouterr().err


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def test_demo_served_keyless_and_approvals_work_in_browser(tmp_path):
    pw = pytest.importorskip("playwright.sync_api")
    port, home = free_port(), tmp_path / "demo"
    env = {
        **os.environ,
        "OPENROUTER_API_KEY": "",
        "GROQ_API_KEY": "",
        "OPENAI_API_KEY": "",
        "PYTHONIOENCODING": "utf-8",
    }
    proc = subprocess.Popen(
        [sys.executable, "-m", "foreman.cli", "demo", "--home", str(home), "--port", str(port)],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    try:
        for _ in range(100):
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/healthz", timeout=1) as resp:
                    if resp.read() == b"ok":
                        break
            except OSError:
                time.sleep(0.1)
        with pw.sync_playwright() as p:
            b = p.chromium.launch()
            try:
                page = b.new_page()
                page.goto(f"http://127.0.0.1:{port}/")
                page.wait_for_selector("text=jira_create_issue")
                assert page.locator("#t-pending .v").inner_text() == "2"
                for expected in ("1", "0"):  # each click decides one approval
                    page.get_by_role("button", name="Approve").first.click()
                    page.wait_for_function(
                        "n => document.querySelector('#t-pending .v').textContent === n",
                        arg=expected,
                        timeout=15000,
                    )
                page.wait_for_selector("text=Nothing waiting", timeout=15000)
            finally:
                b.close()
        db = sqlite3.connect(home / "foreman.db")
        try:
            rt = Runtime(db)
            plan = next(r for r in rt.list(50) if r.agent == "plan")
            for _ in range(200):  # resumes run on the server's background threads
                if rt.get(plan.id).status == "done":
                    break
                time.sleep(0.05)
            assert rt.get(plan.id).status == "done"
            assert "BILL-231" in rt.get(plan.id).output
        finally:
            db.close()
        note = home / "vault" / "snippets" / "stripe-idempotency.md"
        for _ in range(200):
            if note.exists():
                break
            time.sleep(0.05)
        assert note.read_text(encoding="utf-8").startswith("# Stripe webhook idempotency")
    finally:
        proc.terminate()
        proc.wait(10)
        if proc.stdout:
            proc.stdout.close()


def test_rebuild_over_existing_sandbox_with_readonly_git_objects(tmp_path):
    home = tmp_path / "home"
    demo.build(home)
    demo.build(home)  # used to crash on Windows: git objects are read-only
    assert (home / "foreman.db").exists()


def test_build_refuses_to_wipe_a_non_demo_directory(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    (home / "important.txt").write_text("do not delete", encoding="utf-8")
    with pytest.raises(FileExistsError, match="refusing to wipe"):
        demo.build(home)
    assert (home / "important.txt").read_text(encoding="utf-8") == "do not delete"
    assert not (home / "foreman.db").exists()


def test_build_refuses_to_wipe_a_file(tmp_path):
    home = tmp_path / "home.txt"
    home.write_text("not a directory", encoding="utf-8")
    with pytest.raises(FileExistsError, match="is not a directory"):
        demo.build(home)
    assert home.read_text(encoding="utf-8") == "not a directory"


def test_build_rebuilds_over_a_previous_demo_sandbox(tmp_path):
    home = tmp_path / "home"
    demo.build(home)
    assert (home / demo._DEMO_MARKER).exists()
    demo.build(home)  # marker present: idempotent rebuild is allowed
    assert (home / "foreman.db").exists()


def test_build_into_an_empty_directory_is_allowed(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    demo.build(home)
    assert (home / "foreman.db").exists()
    assert (home / demo._DEMO_MARKER).exists()
