"""The one place Foreman sends HTTP requests from, so every caller gets the same rules:
http(s) only, a timeout, a size limit, and credentials that stay with the server they are for."""

from __future__ import annotations

import urllib.error
import urllib.request
from typing import Any
from urllib.parse import urlsplit

from .urls import assert_http_url

MAX_RESPONSE = 32 * 1024 * 1024  # bytes; far above any reply Foreman asks for


def _same_server(old: str, new: str) -> bool:
    a, b = urlsplit(old), urlsplit(new)
    if a.hostname != b.hostname:
        return False
    default = {"http": 80, "https": 443}
    ports = (a.port or default.get(a.scheme), b.port or default.get(b.scheme))
    return (a.scheme == b.scheme and ports[0] == ports[1]) or (
        a.scheme == "http" and b.scheme == "https" and ports == (80, 443)
    )


class _Redirects(urllib.request.HTTPRedirectHandler):
    """urllib repeats every header, `Authorization` too, to whatever server a redirect names."""

    def redirect_request(
        self, req: urllib.request.Request, fp: Any, code: int, msg: str, headers: Any, newurl: str
    ) -> urllib.request.Request | None:
        if urlsplit(newurl).scheme.lower() not in ("http", "https"):
            why = "refused: this redirect does not lead to an http(s) address"
            raise urllib.error.HTTPError(req.full_url, code, why, headers, fp)
        if req.has_header("Authorization") and not _same_server(req.full_url, newurl):
            why = "refused: this redirect would send the credentials to another server"
            raise urllib.error.HTTPError(req.full_url, code, why, headers, fp)
        if code in (301, 302) and req.get_method() not in ("GET", "HEAD"):
            # urllib would repeat it as a GET without the body, and that answers 200 too. After
            # a 303 a GET is right: the request was carried out, its result is over there.
            to = urlsplit(newurl)
            why = f"refused: the address has moved to {to.scheme}://{to.hostname}; use the new one"
            raise urllib.error.HTTPError(req.full_url, code, why, headers, fp)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def send(
    url: str,
    *,
    timeout: float,
    method: str = "GET",
    data: bytes | None = None,
    headers: dict[str, str] | None = None,
) -> bytes:
    """The response body. Raises what urllib raises, and ValueError for a bad URL or a reply
    that is too large."""
    req = urllib.request.Request(
        assert_http_url(url), data=data, method=method, headers=headers or {}
    )
    with urllib.request.build_opener(_Redirects).open(req, timeout=timeout) as resp:
        body: bytes = resp.read(MAX_RESPONSE + 1)
    if len(body) > MAX_RESPONSE:
        raise ValueError(f"the reply is larger than {MAX_RESPONSE} bytes")
    return body
