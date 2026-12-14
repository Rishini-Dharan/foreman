"""Statement coverage for foreman/commands/serve.py (serve, mcp, proxy handlers).

The handlers are reached through `foreman.cli`, which re-exports them, and the
process-level collaborators (dashboard, stdio downstream, MCP transport) are
faked so nothing binds a port or spawns a subprocess.
"""

from __future__ import annotations

import os
from types import SimpleNamespace

import pytest

from foreman import cli
from foreman.commands import serve as serve_mod
from foreman.runtime import Runtime
from foreman.store import Store

NO_KEYS = (
    "FOREMAN_DB_URL",
    "FOREMAN_MCP_TOKEN",
    "FOREMAN_ALLOW_AUTO_APPROVE",
)


class FakeHTTPD:
    """Minimal httpd: the handlers only call serve_forever/server_close."""

    def __init__(self, address: tuple[str, int] = ("127.0.0.1", 4321)):
        self.server_address = address
        self.forever = 0
        self.closed = 0

    def serve_forever(self) -> None:
        self.forever += 1

    def server_close(self) -> None:
        self.closed += 1


class InterruptedHTTPD(FakeHTTPD):
    def serve_forever(self) -> None:
        self.forever += 1
        raise KeyboardInterrupt


class FakeServer:
    instances: list[FakeServer] = []

    def __init__(self, tools, runtime, policy, extra=None):
        self.tools = tools
        self.rt = runtime
        self.policy = policy
        self.extra = extra or {}
        self.served = 0
        FakeServer.instances.append(self)

    def serve(self) -> None:
        self.served += 1


class FakeStdioMCPClient:
    instances: list[FakeStdioMCPClient] = []

    def __init__(self, command, *, response_timeout=None):
        self.command = command
        self.response_timeout = response_timeout
        self.started = 0
        self.closed = 0
        FakeStdioMCPClient.instances.append(self)

    def start(self) -> None:
        self.started += 1

    def close(self) -> None:
        self.closed += 1


class FakeProxyServer:
    instances: list[FakeProxyServer] = []

    def __init__(self, downstream, runtime, policy, output_limit=0, audit_path=None):
        self.downstream = downstream
        self.rt = runtime
        self.policy = policy
        self.output_limit = output_limit
        self.audit_path = audit_path
        self.runs = []
        self.served = 0
        self.stopped = 0
        FakeProxyServer.instances.append(self)

    def serve(self) -> None:
        self.served += 1

    def stop_watcher(self) -> None:
        self.stopped += 1

    def resume_run(self, rid: str) -> None:
        self.runs.append(rid)


class InterruptedProxyServer(FakeProxyServer):
    def serve(self) -> None:
        self.served += 1
        raise KeyboardInterrupt


@pytest.fixture
def home(tmp_path, monkeypatch):
    """Isolated FOREMAN_HOME, so config.load() and Store() stay inside tmp_path."""
    monkeypatch.setenv("FOREMAN_HOME", str(tmp_path))
    for key in NO_KEYS:
        monkeypatch.delenv(key, raising=False)
    return tmp_path


@pytest.fixture(autouse=True)
def _cleanup():
    yield
    while cli._OPEN:
        cli._OPEN.pop().close()
    FakeServer.instances.clear()
    FakeStdioMCPClient.instances.clear()
    FakeProxyServer.instances.clear()


def _proxy_args(**overrides):
    args = {
        "downstream": ["--", "echo"],
        "policy": None,
        "audit_log": None,
        "output_limit": 1024,
        "response_timeout": None,
        "dashboard": False,
        "bind": "127.0.0.1",
        "port": 0,
    }
    args.update(overrides)
    return SimpleNamespace(**args)


# --- cmd_serve ---------------------------------------------------------------------


def test_cmd_serve_serves_until_interrupted(home, monkeypatch):
    httpd = FakeHTTPD()
    seen = {}

    def fake_dashboard(cfg, on_approved, *, bind, port):
        seen.update(bind=bind, port=port)
        return object(), httpd, "http://127.0.0.1:4321/"

    monkeypatch.setattr(serve_mod, "_start_dashboard", fake_dashboard)
    args = SimpleNamespace(bind="127.0.0.1", port=8765, open=False, demo=False)
    assert cli.cmd_serve(args) == 0
    assert seen == {"bind": "127.0.0.1", "port": 8765}
    assert httpd.forever == 1 and httpd.closed == 1


def test_cmd_serve_ctrl_c_still_closes_server(home, monkeypatch):
    httpd = InterruptedHTTPD()
    monkeypatch.setattr(
        serve_mod, "_start_dashboard", lambda *a, **k: (object(), httpd, "http://127.0.0.1:1/")
    )
    args = SimpleNamespace(bind="127.0.0.1", port=8765, open=False, demo=False)
    assert cli.cmd_serve(args) == 0
    assert httpd.forever == 1 and httpd.closed == 1


def test_cmd_serve_open_flag_opens_browser(home, monkeypatch):
    httpd = FakeHTTPD()
    opened = []
    monkeypatch.setattr(
        serve_mod, "_start_dashboard", lambda *a, **k: (object(), httpd, "http://127.0.0.1:1/")
    )
    monkeypatch.setattr(serve_mod.webbrowser, "open", opened.append)
    args = SimpleNamespace(bind="127.0.0.1", port=8765, open=True, demo=False)
    assert cli.cmd_serve(args) == 0
    assert opened == ["http://127.0.0.1:1/"]


def _install_resume_fakes(monkeypatch):
    """Keep the dashboard's on_approved callback offline: no connectors, no LLM."""
    resumed = SimpleNamespace(records=[], policy=object())

    class FakeResult:
        status = "done"

    def fake_resume(rid, tools, gw, store, policy, approve=None):
        resumed.records.append((rid, store, policy))
        if rid == "boom":
            raise RuntimeError("downstream died")
        return FakeResult()

    monkeypatch.setattr(serve_mod, "_tools", lambda store, conns: [])
    monkeypatch.setattr(serve_mod, "Gateway", lambda store: object())
    monkeypatch.setattr(serve_mod.connectors, "build", lambda cfg: [])
    monkeypatch.setattr(serve_mod, "_policy", lambda: resumed.policy)
    monkeypatch.setattr(serve_mod.service, "resume_run", fake_resume)
    return resumed


def test_cmd_serve_on_approved_resumes_run(home, monkeypatch, capsys):
    httpd = FakeHTTPD()
    captured = {}
    resumed = _install_resume_fakes(monkeypatch)

    def fake_dashboard(cfg, on_approved, *, bind, port):
        captured["on_approved"] = on_approved
        return object(), httpd, "http://127.0.0.1:1/"

    monkeypatch.setattr(serve_mod, "_start_dashboard", fake_dashboard)
    args = SimpleNamespace(bind="127.0.0.1", port=8765, open=False, demo=False)
    assert cli.cmd_serve(args) == 0

    captured["on_approved"]("r1")
    assert "[foreman] run r1 -> done" in capsys.readouterr().err
    assert resumed.records[0][0] == "r1"
    assert resumed.records[0][2] is resumed.policy

    captured["on_approved"]("boom")
    assert "[foreman] resume boom failed: downstream died" in capsys.readouterr().err


def test_cmd_serve_on_approved_uses_demo_tools(home, monkeypatch, capsys):
    from foreman import demo

    httpd = FakeHTTPD()
    captured = {}
    _install_resume_fakes(monkeypatch)
    seen = {}

    def fake_demo_tools(store, vault):
        seen["vault"] = vault
        return ["demo-tool"]

    monkeypatch.setattr(demo, "demo_tools", fake_demo_tools)
    monkeypatch.setattr(demo, "DemoLLM", lambda: object())

    def fake_dashboard(cfg, on_approved, *, bind, port):
        captured["on_approved"] = on_approved
        return object(), httpd, "http://127.0.0.1:1/"

    monkeypatch.setattr(serve_mod, "_start_dashboard", fake_dashboard)
    args = SimpleNamespace(bind="127.0.0.1", port=8765, open=False, demo=True)
    assert cli.cmd_serve(args) == 0
    captured["on_approved"]("r2")
    assert "vault" in seen
    assert "[foreman] run r2 -> done" in capsys.readouterr().err


def test_cmd_demo_marks_demo_and_serves(home, tmp_path, monkeypatch, capsys):
    demo_home = tmp_path / "demo-home"
    served = {}

    def fake_build(path):
        return {"home": str(path)}

    def fake_serve(args):
        served.update(demo=args.demo, home=args.home)
        return 0

    monkeypatch.setattr("foreman.demo.build", fake_build)
    monkeypatch.setattr(serve_mod, "cmd_serve", fake_serve)
    args = SimpleNamespace(
        home=str(demo_home), port=8765, bind="127.0.0.1", open=False, no_serve=False
    )
    assert cli.cmd_demo(args) == 0
    assert served == {"demo": True, "home": str(demo_home)}
    assert os.environ["FOREMAN_HOME"] == str(demo_home)
    assert "demo sandbox" in capsys.readouterr().out


# --- cmd_mcp -----------------------------------------------------------------------


def test_cmd_mcp_stdio_serves_extra_tools(home, monkeypatch, capsys):
    monkeypatch.setattr(serve_mod, "Server", FakeServer)
    # Patch the common module's _standup_text since _make_mcp_extra_tools uses it
    import foreman.commands.common as common_mod

    monkeypatch.setattr(
        common_mod,
        "_standup_text",
        lambda cfg, gw, conns, days, use_llm, store=None: ("standup draft", "plain", {}),
    )
    args = SimpleNamespace(
        http=False, token=None, bind="127.0.0.1", port=0, allow_unauthenticated=False
    )
    assert cli.cmd_mcp(args) == 0

    srv = FakeServer.instances[0]
    assert srv.served == 1
    assert set(srv.extra) == {"foreman_standup", "foreman_approvals"}
    standup_def, standup_handler = srv.extra["foreman_standup"]
    assert standup_def["name"] == "foreman_standup"
    assert standup_def["annotations"] == {"readOnlyHint": True}
    assert standup_handler({"days": 2}) == "standup draft"
    approvals_def, approvals_handler = srv.extra["foreman_approvals"]
    # approvals tool now has pagination parameters
    assert approvals_def["inputSchema"]["type"] == "object"
    assert "limit" in approvals_def["inputSchema"]["properties"]
    assert "offset" in approvals_def["inputSchema"]["properties"]
    assert approvals_handler({}, None) == "no pending approvals"
    assert "foreman mcp:" in capsys.readouterr().err


def test_cmd_mcp_http_serves_with_token(home, monkeypatch, capsys):
    httpd = FakeHTTPD(address=("127.0.0.1", 9123))
    seen = {}

    def fake_serve_http(srv, bind, port, token, auth_store):
        seen.update(srv=srv, bind=bind, port=port, token=token, auth=auth_store)
        return httpd

    monkeypatch.setattr("foreman.mcp_server.serve_http", fake_serve_http)
    monkeypatch.setattr(serve_mod, "Server", FakeServer)
    args = SimpleNamespace(
        http=True, token="tok", bind="127.0.0.1", port=0, allow_unauthenticated=False
    )
    assert cli.cmd_mcp(args) == 0
    assert seen["srv"] is FakeServer.instances[0]
    assert (seen["bind"], seen["port"]) == ("127.0.0.1", 0)
    assert seen["token"] == "tok"
    assert type(seen["auth"]).__name__ == "AuthStore"
    assert httpd.forever == 1 and httpd.closed == 1
    err = capsys.readouterr().err
    assert "mcp-http: http://127.0.0.1:9123/mcp" in err
    assert "token required" in err


def test_cmd_mcp_http_ctrl_c_still_closes_server(home, monkeypatch):
    httpd = InterruptedHTTPD()
    monkeypatch.setattr("foreman.mcp_server.serve_http", lambda *a, **k: httpd)
    monkeypatch.setattr(serve_mod, "Server", FakeServer)
    args = SimpleNamespace(
        http=True, token=None, bind="127.0.0.1", port=0, allow_unauthenticated=False
    )
    assert cli.cmd_mcp(args) == 0
    assert httpd.forever == 1 and httpd.closed == 1


# --- cmd_proxy ---------------------------------------------------------------------


def _install_proxy_fakes(monkeypatch, proxy_cls=FakeProxyServer):
    monkeypatch.setattr("foreman.mcp_proxy.StdioMCPClient", FakeStdioMCPClient)
    monkeypatch.setattr("foreman.mcp_proxy.ProxyServer", proxy_cls)


def test_cmd_proxy_wraps_downstream_and_cleans_up(home, monkeypatch, capsys):
    _install_proxy_fakes(monkeypatch)
    args = _proxy_args()
    assert cli.cmd_proxy(args) == 0

    client = FakeStdioMCPClient.instances[0]
    assert client.command == ["echo"]  # the leading "--" is stripped
    assert client.response_timeout is None
    assert client.started == 1
    assert client.closed == 1
    proxy = FakeProxyServer.instances[0]
    assert proxy.downstream is client
    assert proxy.output_limit == 1024
    assert proxy.audit_path == home / "logs" / "mcp-proxy.jsonl"
    assert proxy.served == 1
    assert proxy.stopped == 1
    assert "foreman proxy: wrapping echo" in capsys.readouterr().err


def test_cmd_proxy_zero_timeout_disables_and_ctrl_c_returns_0(home, monkeypatch):
    _install_proxy_fakes(monkeypatch, InterruptedProxyServer)
    args = _proxy_args(response_timeout=0, policy=str(home / "custom-policy.toml"))
    assert cli.cmd_proxy(args) == 0

    client = FakeStdioMCPClient.instances[0]
    assert client.response_timeout is None
    assert client.closed == 1
    proxy = FakeProxyServer.instances[0]
    assert proxy.served == 1
    assert proxy.stopped == 1


def test_cmd_proxy_dashboard_resumes_proxy_runs(home, monkeypatch, capsys):
    _install_proxy_fakes(monkeypatch)
    resumed = _install_resume_fakes(monkeypatch)
    httpd = FakeHTTPD()
    captured = {}

    def fake_dashboard(cfg, on_approved, *, bind, port):
        captured["on_approved"] = on_approved
        return object(), httpd, "http://127.0.0.1:1/"

    monkeypatch.setattr(serve_mod, "_start_dashboard", fake_dashboard)
    with Store(home / "foreman.db") as store:
        rt = Runtime(store.db)
        rid = rt.create("mcp_proxy_tool", "{}")
        other = rt.create("ask", "plain run")
    args = _proxy_args(dashboard=True)
    assert cli.cmd_proxy(args) == 0
    assert httpd.closed == 1

    captured["on_approved"](rid)
    proxy = FakeProxyServer.instances[0]
    assert proxy.runs == [rid]

    # A non-proxy run is resumed by this process (fake resume_run keeps it offline).
    captured["on_approved"](other)
    assert [r[0] for r in resumed.records] == [other]

    captured["on_approved"]("missing-run")
    assert "resume missing-run failed" in capsys.readouterr().err
