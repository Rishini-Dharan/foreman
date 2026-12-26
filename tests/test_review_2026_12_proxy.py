"""Regression tests for the December 2026 review: the MCP proxy and the browser tools."""

from __future__ import annotations

import sqlite3
import sys
import time

import pytest

from foreman.connectors.browser import BrowserConnector
from foreman.mcp_proxy import ProxyServer, StdioMCPClient
from foreman.policy import Policy
from foreman.runtime import ATTENTION, DONE, RUNNING, Runtime

SERVER = r"""
import json, pathlib, sys, time

log = pathlib.Path(sys.argv[1])

def send(**m):
    print(json.dumps({"jsonrpc": "2.0", **m}), flush=True)

for line in sys.stdin:
    msg = json.loads(line)
    method, mid, p = msg.get("method"), msg.get("id"), msg.get("params") or {}
    if mid is None or method is None:
        continue
    with log.open("a") as f:
        f.write(method + " " + str(p.get("name", "")) + "\n")
    if method == "initialize":
        send(id=mid, result={"protocolVersion": "2025-06-18", "serverInfo": {"name": "f"},
                             "capabilities": {"tools": {}, "resources": {}, "prompts": {}}})
    elif method == "tools/list":
        if p.get("cursor"):
            send(id=mid, result={"tools": [{"name": "second"}]})
        else:
            names = ["ok", "slow", "asks"]
            tools = [{"name": n, "annotations": {"readOnlyHint": True}} for n in names]
            tools.append({"name": "slow_write"})
            send(id=mid, result={"tools": tools, "nextCursor": "p2"})
    elif p["name"].startswith("slow"):
        time.sleep(30)
    elif p["name"] == "asks":
        send(id="q1", method="sampling/createMessage", params={})
        answer = json.loads(sys.stdin.readline())
        text = "refused" if "error" in answer else "?"
        send(id=mid, result={"content": [{"type": "text", "text": text}]})
    else:
        send(id=mid, result={"content": [{"type": "text", "text": "fine"}]})
"""


@pytest.fixture
def wrap(tmp_path):
    script, log = tmp_path / "server.py", tmp_path / "log.txt"
    script.write_text(SERVER, encoding="utf-8")
    opened = []

    def start(policy=None, rt=None, *extra):
        client = StdioMCPClient(
            [sys.executable, "-u", str(script), str(log), *extra], response_timeout=1.5
        )
        client.start()
        opened.append(client)
        rt = rt or Runtime(sqlite3.connect(":memory:", check_same_thread=False))
        proxy = ProxyServer(client, rt, policy or Policy())
        rpc(proxy, "initialize", {"protocolVersion": "2025-06-18"})
        return proxy

    start.log = log
    yield start
    for c in opened:
        c.close()


def rpc(proxy, method, params=None):
    return proxy.handle({"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}})


def use(proxy, name):
    return rpc(proxy, "tools/call", {"name": name, "arguments": {}})


def test_every_page_of_tools_is_listed(wrap):
    names = [t["name"] for t in rpc(wrap(), "tools/list")["result"]["tools"]]
    assert "second" in names and "ok" in names


def test_only_tools_are_advertised(wrap):
    caps = rpc(wrap(), "initialize", {})["result"]["capabilities"]
    assert list(caps) == ["tools"]


def test_a_question_from_the_server_gets_an_answer(wrap):
    assert use(wrap(), "asks")["result"]["content"][0]["text"] == "refused"


def test_the_server_is_started_again_after_a_timeout(wrap):
    proxy = wrap()
    started = time.monotonic()
    use(proxy, "slow")
    assert time.monotonic() - started < 15  # not the 30 s the server would sleep
    assert use(proxy, "ok")["result"]["content"][0]["text"] == "fine"
    assert wrap.log.read_text().count("initialize") == 2  # the new process got its handshake


def test_a_write_that_timed_out_waits_for_a_person(wrap):
    proxy = wrap(Policy(default_write="allow"))
    use(proxy, "slow_write")
    run = proxy.rt.list(1)[0]
    assert run.status == ATTENTION and "foreman confirm" in run.error
    assert proxy.resume_approved() == 0  # nobody has answered yet
    proxy.rt.settle(run.id, "yes")
    assert proxy.resume_approved() == 1
    assert proxy.rt.get(run.id).status == DONE
    assert wrap.log.read_text().count("slow_write") == 1


def test_a_proxy_leaves_the_runs_of_another_server_alone(wrap):
    ask = Policy(tools={"ok": "ask"})
    first = wrap(ask)
    second = wrap(ask, first.rt, "other-server")
    use(first, "ok")
    aid, rid, *_ = first.rt.pending_approvals()[0]
    first.rt.decide(aid, True)
    assert second.resume_approved() == 0
    assert first.resume_approved() == 1 and first.rt.get(rid).status == DONE


def test_an_approved_call_whose_proxy_died_is_finished(wrap):
    proxy = wrap(Policy(tools={"ok": "ask"}))
    use(proxy, "ok")
    aid, rid, *_ = proxy.rt.pending_approvals()[0]
    proxy.rt.decide(aid, True)
    # the process died after taking the run, before it called the server
    proxy.rt.db.execute("UPDATE runs2 SET status=?, updated=0 WHERE id=?", (RUNNING, rid))
    proxy.rt.db.commit()
    assert proxy.resume_approved() == 1
    assert proxy.rt.get(rid).status == DONE


PRIVATE = [
    "http://127.0.0.1:8765/",
    "http://localhost./",
    "http://x.localhost/",
    "http://169.254.169.254/latest/meta-data/",
    "http://192.168.1.1/",
    "http://[::1]/",
    "http://[::ffff:127.0.0.1]/",
    "http://2130706433/",
    "http://0x7f.1/",
    "http://127.1/",
    "http://100.64.0.1/",
    "http://metadata.google.internal/",
    "file:///etc/passwd",
]


@pytest.mark.parametrize("url", PRIVATE)
def test_browse_tools_refuse_private_addresses(monkeypatch, url):
    opened = []
    c = BrowserConnector()
    for name in ("text", "screenshot", "links"):
        monkeypatch.setattr(c, name, opened.append)
    for tool in c.tools():
        with pytest.raises(ValueError):
            tool.fn(url=url)
    assert opened == []


def test_browse_tools_still_open_public_pages(monkeypatch):
    c = BrowserConnector()
    monkeypatch.setattr(c, "text", lambda url: "page " + url)
    tool = {t.name: t for t in c.tools()}["browse_text"]
    assert tool.fn(url="https://example.com/") == "page https://example.com/"
    assert tool.fn(url="http://93.184.215.14/") == "page http://93.184.215.14/"
