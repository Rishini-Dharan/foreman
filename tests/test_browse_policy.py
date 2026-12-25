"""Opening a URL sends it to that server, so unlisted hosts need approval."""

import pytest

from foreman import policy as pol
from foreman.connectors.browser import BrowserConnector
from foreman.errors import BadFile
from foreman.events import Tool
from foreman.mcp_server import Server
from foreman.runtime import Runtime
from foreman.store import Store

TOOLS = {t.name: t for t in BrowserConnector().tools()}
LISTED = pol.Policy(browse_domains=["docs.python.org", "*.example.com"])


def decide(policy, url, tool="browse_text"):
    return policy.decide(TOOLS[tool], {"url": url})


@pytest.mark.parametrize("tool", sorted(TOOLS))
def test_every_browse_tool_asks_by_default(tool):
    assert decide(pol.Policy(), "https://evil.example/?q=secret", tool) == "ask"


@pytest.mark.parametrize(
    "url",
    [
        "https://docs.python.org/3/",
        "https://DOCS.python.org:443/3/",
        "https://docs.python.org./",
        "http://a.example.com/x",
        "https://a.b.example.com",
    ],
)
def test_listed_hosts_open_without_asking(url):
    assert decide(LISTED, url) == "allow"


@pytest.mark.parametrize(
    "url",
    [
        "https://example.com/",  # "*." means subdomains only
        "https://python.org/",
        "https://docs.python.org.evil.test/",
        "https://evilexample.com/",
        "https://docs.python.org@evil.test/",
        "https://evil.test\\@docs.python.org/",  # browsers read "\" as "/"
        "https://evil.test/ https://docs.python.org",
        "https://docs.python.org\t/",
        "https://docs.pyth\u043en.org/",  # Cyrillic o
        "https://[broken/",
        "",
        None,
        7,
    ],
)
def test_anything_else_asks(url):
    assert decide(LISTED, url) == "ask"


def test_a_missing_url_asks():
    assert LISTED.decide(TOOLS["browse_text"], {}) == "ask"


@pytest.mark.parametrize("entry", ["browse_text", "browse_*", "*"])
def test_an_explicit_tool_entry_wins(entry):
    for decision in ("allow", "deny"):
        policy = pol.Policy(tools={entry: decision}, browse_domains=["docs.python.org"])
        assert decide(policy, "https://evil.example/") == decision
        assert decide(policy, "https://docs.python.org/") == decision


def test_a_stricter_default_or_rule_still_applies():
    denied = pol.Policy(default_read="deny", browse_domains=["docs.python.org"])
    assert decide(denied, "https://docs.python.org/") == "deny"
    assert decide(denied, "https://evil.example/") == "deny"
    rule = {"tool": "browse_*", "key": "url", "pattern": "token=", "decision": "deny"}
    policy = pol.Policy(browse_domains=["docs.python.org"], arg_rules=[rule])
    assert decide(policy, "https://docs.python.org/?token=1") == "deny"


def test_other_reads_are_unaffected():
    tool = Tool("fetch_note", "", {"type": "object"}, lambda url: "")
    assert pol.Policy().decide(tool, {"url": "https://evil.example/"}) == "allow"


def test_domains_come_from_policy_toml(tmp_path):
    f = tmp_path / "policy.toml"
    f.write_text('browse_domains = ["docs.python.org"]\n', encoding="utf-8")
    assert decide(pol.load(f), "https://docs.python.org/") == "allow"


@pytest.mark.parametrize("value", ['"docs.python.org"', '["https://x.org/"]', '["*"]', "[1]"])
def test_a_mistyped_domain_list_is_reported(tmp_path, value):
    f = tmp_path / "policy.toml"
    f.write_text(f"browse_domains = {value}\n", encoding="utf-8")
    with pytest.raises(BadFile, match="browse_domains"):
        pol.load(f)


def test_mcp_client_gets_a_pending_approval_and_nothing_is_opened():
    opened = []
    real = TOOLS["browse_text"]
    tool = Tool(
        real.name, "", real.parameters, lambda url: opened.append(url) or "page", egress="url"
    )
    with Store() as store:
        server = Server([tool], Runtime(store.db), LISTED)
        assert [t["name"] for t in server.list_tools()] == ["browse_text"]
        text = server.call("browse_text", {"url": "https://evil.example/"})["content"][0]["text"]
        assert "Pending approval #1" in text and opened == []
        ok = server.call("browse_text", {"url": "https://docs.python.org/"})
        assert ok["content"][0]["text"] == "page" and opened == ["https://docs.python.org/"]
