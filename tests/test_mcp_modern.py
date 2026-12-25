"""MCP 2026-07-28: no handshake or sessions; every request names its protocol version."""

import base64
import io
import json

import pytest
from test_mcp_http import ACCEPT, http_env, req, rpc  # noqa: F401 - fixture and helpers

from foreman import policy as pol
from foreman.events import Tool
from foreman.mcp_server import Server
from foreman.runtime import Runtime
from foreman.store import Store

V = "2026-07-28"
KEY = "io.modelcontextprotocol/"


def meta(version=V, **drop):
    m = {KEY + "protocolVersion": version, KEY + "clientCapabilities": {}}
    return {k: v for k, v in m.items() if k.removeprefix(KEY) not in drop}


def message(method, version=V, **params):
    params["_meta"] = meta(version)
    return {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}


@pytest.fixture
def server():
    with Store() as store:
        tool = Tool("read_x", "Read X.", {"type": "object"}, lambda: "x-data")
        yield Server([tool], Runtime(store.db), pol.Policy())


def test_discover(server):
    r = server.handle(message("server/discover"))["result"]
    assert r["supportedVersions"][0] == V and "2025-06-18" in r["supportedVersions"]
    assert r["resultType"] == "complete" and "tools" in r["capabilities"]
    assert r["_meta"][KEY + "serverInfo"]["name"] == "foreman"
    assert r["ttlMs"] >= 0 and r["cacheScope"] == "private"


def test_tools_work_without_a_handshake(server):
    listed = server.handle(message("tools/list"))["result"]
    assert [t["name"] for t in listed["tools"]] == ["read_x"]
    assert listed["resultType"] == "complete" and listed["ttlMs"] >= 0
    called = server.handle(message("tools/call", name="read_x"))["result"]
    assert called["content"][0]["text"] == "x-data" and called["resultType"] == "complete"
    assert "ttlMs" not in called and KEY + "serverInfo" in called["_meta"]


def test_unsupported_version_names_the_supported_ones(server):
    e = server.handle(message("tools/list", version="2099-01-01"))["error"]
    assert e["code"] == -32022 and e["data"]["requested"] == "2099-01-01"
    assert V in e["data"]["supported"]


def test_request_without_client_capabilities_is_malformed(server):
    msg = message("tools/list")
    msg["params"]["_meta"] = meta(clientCapabilities=True)
    assert server.handle(msg)["error"]["code"] == -32602


@pytest.mark.parametrize("method", ["initialize", "ping"])
def test_methods_removed_from_the_new_version(server, method):
    assert server.handle(message(method))["error"]["code"] == -32601


def test_older_clients_see_no_new_fields(server):
    r = server.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})["result"]
    assert set(r) == {"tools"}


def test_stdio_probe(server):
    out = io.StringIO()
    server.serve(io.StringIO(json.dumps(message("server/discover")) + "\n"), out)
    assert V in json.loads(out.getvalue())["result"]["supportedVersions"]


# --- Streamable HTTP -----------------------------------------------------------------


def post(env, msg, **headers):
    h = {**ACCEPT, "MCP-Protocol-Version": V, "Mcp-Method": msg["method"]}
    if "name" in msg["params"]:
        h["Mcp-Name"] = msg["params"]["name"]
    h.update({k.replace("_", "-"): v for k, v in headers.items()})
    h = {k: v for k, v in h.items() if v is not None}
    status, hdrs, body, _ = req(env["port"], "POST", "/mcp", body=msg, headers=h)
    return status, hdrs, body


def test_http_call_ignores_and_never_issues_sessions(http_env):  # noqa: F811
    msg = message("tools/call", name="read_x")
    status, hdrs, body = post(http_env, msg, Mcp_Session_Id="stale")
    assert status == 200 and body["result"]["content"][0]["text"] == "x-data"
    assert "mcp-session-id" not in hdrs


def test_http_accepts_an_encoded_name(http_env):  # noqa: F811
    name = "=?base64?" + base64.b64encode(b"read_x").decode() + "?="
    assert post(http_env, message("tools/call", name="read_x"), Mcp_Name=name)[0] == 200


@pytest.mark.parametrize(
    "headers",
    [
        {"MCP_Protocol_Version": None},
        {"MCP_Protocol_Version": "2025-06-18"},
        {"Mcp_Method": None},
        {"Mcp_Method": "tools/list"},
        {"Mcp_Name": None},
        {"Mcp_Name": "write_x"},
        {"Mcp_Name": "=?base64?%%%?="},
    ],
)
def test_http_headers_must_match_the_body(http_env, headers):  # noqa: F811
    """A gateway may have allowed the call because of its headers."""
    status, _, body = post(http_env, message("tools/call", name="read_x"), **headers)
    assert status == 400 and body["error"]["code"] == -32020 and body["id"] == 1


@pytest.mark.parametrize("method", ["tools/list", "tools/call"])
@pytest.mark.parametrize("params", [{}, []])
def test_http_header_alone_is_not_enough(http_env, method, params):  # noqa: F811
    msg = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
    status, _, body = post(http_env, msg)
    assert status == 400 and body["error"]["code"] == -32020


def test_http_error_statuses(http_env):  # noqa: F811
    old = message("tools/list", version="2099-01-01")
    status, _, body = post(http_env, old, MCP_Protocol_Version="2099-01-01")
    assert status == 400 and body["error"]["code"] == -32022
    status, _, body = post(http_env, message("resources/list"))
    assert status == 404 and body["error"]["code"] == -32601


def test_http_refuses_a_batch_of_new_style_requests(http_env):  # noqa: F811
    batch = [message("tools/list"), message("tools/list")]
    status, _, body, _ = req(http_env["port"], "POST", "/mcp", body=batch, headers=ACCEPT)
    assert status == 400 and body["error"]["code"] == -32600


def test_http_older_clients_still_get_a_session(http_env):  # noqa: F811
    status, hdrs, _, _ = rpc(http_env["port"], "initialize", {"protocolVersion": "2025-06-18"})
    assert status == 200 and hdrs["mcp-session-id"]
