import pytest

from foreman.auth import _get_json, _post_json
from foreman.connectors.jira import _http as jira_http
from foreman.dashboard import _cookie
from foreman.gateway import _http_post
from foreman.memory import _embed_http
from foreman.urls import assert_http_url


def test_assert_http_url_allows_https():
    assert assert_http_url("https://example.com/api") == "https://example.com/api"


def test_assert_http_url_allows_http():
    assert assert_http_url("http://127.0.0.1:8080/x") == "http://127.0.0.1:8080/x"


def test_assert_http_url_rejects_file_scheme():
    with pytest.raises(ValueError, match="http/https"):
        assert_http_url("file:///etc/passwd")


def test_assert_http_url_rejects_missing_scheme():
    with pytest.raises(ValueError, match="http/https"):
        assert_http_url("example.com/no-scheme")


def test_gateway_rejects_non_http_url():
    with pytest.raises(ValueError, match="http/https"):
        _http_post("file:///tmp/x", {"a": 1}, "k", 1.0)


def test_auth_get_rejects_non_http_url():
    with pytest.raises(ValueError, match="http/https"):
        _get_json("file:///tmp/x", 1.0)


def test_auth_post_rejects_non_http_url():
    with pytest.raises(ValueError, match="http/https"):
        _post_json("ftp://example.com/token", {"a": "b"}, 1.0)


def test_jira_rejects_non_http_url():
    with pytest.raises(ValueError, match="http/https"):
        jira_http("GET", "file:///tmp/jira", "auth")


def test_memory_embedder_rejects_non_http_base():
    with pytest.raises(ValueError, match="http/https"):
        _embed_http("file:///tmp", "k", "m", ["hi"])


def test_dashboard_cookie_malformed_returns_empty():
    # malformed cookie should be treated as no session, not crash
    assert _cookie({"Cookie": "foreman_session=\"unterminated"}, "foreman_session") == ""
    assert _cookie({"Cookie": "not a cookie at all; \x00"}, "foreman_session") == ""
