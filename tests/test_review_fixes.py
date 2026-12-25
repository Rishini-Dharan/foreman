"""Bugs found in the 2026-12-25 review."""

import tomllib
import urllib.error
from pathlib import Path

import pytest

from foreman import cli, config, gateway
from foreman.gateway import Gateway, NoProviderError, Provider
from foreman.mcp_proxy import ProxyServer
from foreman.policy import Policy
from foreman.runtime import Runtime
from foreman.store import Store

ROOT = Path(__file__).parent.parent
ASK = [{"role": "user", "content": "q"}]


@pytest.fixture
def store():
    with Store() as s:
        yield s


def provider(monkeypatch, **kw):
    monkeypatch.setenv("K_P", "x")
    return Provider("p", "https://p.example/v1", "K_P", "m", **kw)


@pytest.mark.parametrize("code", [400, 413, 422])
def test_a_rejected_request_does_not_block_the_provider(monkeypatch, store, code):
    """The provider is healthy: it only refused these messages, e.g. as too long."""

    def post(url, body, key, timeout):
        if body["messages"] != ASK:
            raise urllib.error.HTTPError(url, code, "bad request", None, None)
        return {"choices": [{"message": {"content": "ok"}}]}

    gw = Gateway(store, [provider(monkeypatch)], post=post, sleep=lambda s: None)
    for i in range(4):
        with pytest.raises(NoProviderError, match=str(code)):
            gw.complete([{"role": "user", "content": f"too long {i}"}])
    assert gw.complete(ASK)["content"] == "ok"


def _cost(store, prov, usage):
    reply = {"choices": [{"message": {"content": "ok"}}], "usage": usage}
    Gateway(store, [prov], post=lambda *a: reply).complete(ASK)
    return store.db.execute("SELECT cost_usd FROM llm_calls").fetchone()[0]


TOKENS = {"prompt_tokens": 1_000_000, "completion_tokens": 0}


def test_cost_reported_by_the_provider_beats_the_price_table(monkeypatch, store):
    prov = provider(monkeypatch, usd_per_mtok_in=0.15)
    assert _cost(store, prov, {**TOKENS, "cost": 3.0}) == 3.0


def test_cost_falls_back_to_the_price_table(monkeypatch, store):
    prov = provider(monkeypatch, usd_per_mtok_in=0.15)
    assert _cost(store, prov, {**TOKENS, "cost": None}) == pytest.approx(0.15)


def test_unknown_price_is_not_recorded_as_a_number(monkeypatch, store):
    assert _cost(store, provider(monkeypatch), TOKENS) is None
    assert store.stats()[0][5] == 0  # and `foreman stats` still works


def test_prices_apply_only_to_the_model_they_were_written_for():
    assert gateway._openrouter("openai/gpt-4o-mini").usd_per_mtok_in == 0.15
    other = gateway._openrouter("some/other-model")
    assert (other.model, other.usd_per_mtok_in, other.usd_per_mtok_out) == (
        "some/other-model",
        0,
        0,
    )


class Downstream:
    def request(self, method, params):
        if method == "tools/list":
            return {"result": {"tools": [{"name": "w"}]}}
        return {"result": {"content": [{"type": "text", "text": "ok"}]}}


def test_proxy_names_an_approve_command_that_works(tmp_path, monkeypatch):
    """The proxy process runs the call itself once approved; adding --resume is an error."""
    monkeypatch.setenv("FOREMAN_HOME", str(tmp_path))
    with Store(config.load().db_target) as store:
        proxy = ProxyServer(Downstream(), Runtime(store.db), Policy())
        text = proxy._call_tool("w", {})["content"][0]["text"]
        assert "`foreman approve 1`" in text and "--resume" not in text
        assert cli.main(["approve", "1"]) == 0
        assert proxy.resume_approved() == 1


def test_package_metadata_gives_pypi_a_description_and_links():
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    assert project["readme"] == "README.md"
    assert "github.com/Rishini-Dharan/foreman" in project["urls"]["Repository"]


def test_changelog_is_plain_text():
    assert b"\0" not in (ROOT / "CHANGELOG.md").read_bytes()


def test_container_paths_override_config(tmp_path, monkeypatch):
    """config.toml holds host paths, which do not exist inside a container."""
    f = tmp_path / "config.toml"
    f.write_text('repos = ["C:/code/app"]\nkb_path = "C:/KB"\n', encoding="utf-8")
    assert config.load(f).repos == ["C:/code/app"]
    monkeypatch.setenv("FOREMAN_REPOS", "/workspace/app, /workspace/api")
    monkeypatch.setenv("FOREMAN_KB_PATH", "/kb")
    cfg = config.load(f)
    assert cfg.repos == ["/workspace/app", "/workspace/api"] and cfg.kb_path == "/kb"
