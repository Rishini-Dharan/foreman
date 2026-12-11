"""URL safety helpers."""

from __future__ import annotations

from urllib.parse import urlsplit


def assert_http_url(url: str) -> str:
    """Allow only http/https URLs for outbound requests."""
    scheme = (urlsplit(url).scheme or "").lower()
    if scheme not in {"http", "https"}:
        raise ValueError(f"unsupported URL scheme {scheme!r}; only http/https are allowed")
    return url
