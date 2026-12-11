import pytest

from foreman.urls import assert_http_url


def test_assert_http_url_allows_https():
    assert assert_http_url("https://example.com/api") == "https://example.com/api"


def test_assert_http_url_rejects_file_scheme():
    with pytest.raises(ValueError):
        assert_http_url("file:///etc/passwd")


def test_assert_http_url_rejects_missing_scheme():
    with pytest.raises(ValueError):
        assert_http_url("example.com/no-scheme")
