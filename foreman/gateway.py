"""LLM gateway: one `complete()` over several OpenAI-compatible providers.

Fallback order, per-provider retries with jittered backoff, a circuit breaker,
a response cache, and a cost/latency log for every attempt.
"""

from __future__ import annotations

import hashlib
import http.client
import json
import os
import random
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field

from .store import Store
from .urls import assert_http_url


@dataclass
class Provider:
    name: str
    base_url: str
    key_env: str
    model: str
    usd_per_mtok_in: float = 0.0
    usd_per_mtok_out: float = 0.0
    # circuit breaker state
    failures: int = field(default=0, repr=False)
    open_until: float = field(default=0.0, repr=False)

    @property
    def key(self) -> str:
        return os.environ.get(self.key_env, "").strip()


def _openrouter(model: str) -> Provider:
    """The prices are gpt-4o-mini's. OpenRouter reports the real cost with each reply; if it
    ever does not, no price is better than another model's."""
    known = model == "openai/gpt-4o-mini"
    return Provider(
        "openrouter",
        "https://openrouter.ai/api/v1",
        "OPENROUTER_API_KEY",
        model,
        0.15 if known else 0.0,
        0.60 if known else 0.0,
    )


DEFAULT_PROVIDERS = [
    Provider(
        "groq",
        "https://api.groq.com/openai/v1",
        "GROQ_API_KEY",
        "llama-3.3-70b-versatile",
        0.59,
        0.79,
    ),
    _openrouter(os.environ.get("FOREMAN_OPENROUTER_MODEL") or "openai/gpt-4o-mini"),
    Provider("openai", "https://api.openai.com/v1", "OPENAI_API_KEY", "gpt-4o-mini", 0.15, 0.60),
]


class NoProviderError(RuntimeError):
    pass


def _http_post(url: str, body: dict, key: str, timeout: float) -> dict:
    req = urllib.request.Request(
        assert_http_url(url),
        data=json.dumps(body).encode(),
        method="POST",
        headers={
            "Authorization": f"Bearer {key}",
            "Content-Type": "application/json",
            "X-Title": "foreman",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read())


class Gateway:
    BREAK_AFTER = 3
    BREAK_FOR_S = 60.0

    def __init__(
        self,
        store: Store,
        providers: list[Provider] | None = None,
        post=_http_post,
        retries: int = 2,
        timeout: float = 60.0,
        cache_ttl_s: float = 3600.0,
        sleep=time.sleep,
    ):
        self.store = store
        self.providers = providers if providers is not None else DEFAULT_PROVIDERS
        self.post, self.retries, self.timeout = post, retries, timeout
        self.cache_ttl_s, self.sleep = cache_ttl_s, sleep

    def available(self) -> list[Provider]:
        return [p for p in self.providers if p.key]

    def complete(
        self,
        messages: list[dict],
        tools: list[dict] | None = None,
        temperature: float = 0.2,
        use_cache: bool = True,
        run_id: str | None = None,
    ) -> dict:
        """Return the assistant message dict ({"content":..., "tool_calls":[...]})."""
        key = hashlib.sha256(json.dumps([messages, tools], sort_keys=True).encode()).hexdigest()
        if use_cache and (hit := self.store.cache_get(key, self.cache_ttl_s)):
            self.store.log_call(run_id, provider="cache", model="", ok=1, latency_ms=0, cached=1)
            return hit

        live = self.available()
        if not live:
            raise NoProviderError(
                "no LLM key set (GROQ_API_KEY / OPENROUTER_API_KEY / OPENAI_API_KEY)"
            )

        errors = []
        for p in live:
            rejected = False
            if time.time() < p.open_until:
                errors.append(f"{p.name}: circuit open")
                continue
            for attempt in range(self.retries + 1):
                body = {"model": p.model, "messages": messages, "temperature": temperature}
                if tools:
                    body["tools"] = tools
                t0 = time.perf_counter()
                try:
                    data = self.post(f"{p.base_url}/chat/completions", body, p.key, self.timeout)
                    msg = data["choices"][0]["message"]
                    if not isinstance(msg, dict):
                        raise ValueError("response has no message")
                except (
                    OSError,  # URLError, timeouts, and resets urllib does not wrap
                    http.client.HTTPException,
                    KeyError,
                    ValueError,
                    IndexError,
                    TypeError,  # "choices": null
                ) as exc:
                    err = _describe(exc)
                    self.store.log_call(
                        run_id,
                        provider=p.name,
                        model=p.model,
                        ok=0,
                        cached=0,
                        latency_ms=(time.perf_counter() - t0) * 1000,
                        error=err,
                    )
                    errors.append(f"{p.name}: {err}")
                    rejected = _request_rejected(exc)
                    if not _retryable(exc) or attempt == self.retries:
                        break
                    self.sleep(min(8, 0.5 * 2**attempt) * random.uniform(0.5, 1.5))
                    continue
                usage = data.get("usage") or {}
                pin = usage.get("prompt_tokens") or 0
                pout = usage.get("completion_tokens") or 0
                self.store.log_call(
                    run_id,
                    provider=p.name,
                    model=p.model,
                    ok=1,
                    cached=0,
                    latency_ms=(time.perf_counter() - t0) * 1000,
                    prompt_tokens=pin,
                    completion_tokens=pout,
                    cost_usd=_cost(p, usage, pin, pout),
                )
                p.failures = 0
                if use_cache and not msg.get("tool_calls"):
                    self.store.cache_put(key, msg)
                return msg
            if rejected:
                continue  # the provider is healthy; do not count this towards the breaker
            p.failures += 1
            if p.failures >= self.BREAK_AFTER:
                p.open_until = time.time() + self.BREAK_FOR_S
        raise NoProviderError("all providers failed: " + "; ".join(errors))


def _cost(p: Provider, usage: dict, pin: int, pout: int) -> float | None:
    """What the provider says it charged, else tokens times price. None = price unknown."""
    reported = usage.get("cost")
    if isinstance(reported, (int, float)) and not isinstance(reported, bool):
        return float(reported)
    if not (p.usd_per_mtok_in or p.usd_per_mtok_out):
        return None
    return (pin * p.usd_per_mtok_in + pout * p.usd_per_mtok_out) / 1e6


def _request_rejected(exc: Exception) -> bool:
    """These messages were refused (e.g. too long); another request can still succeed."""
    return isinstance(exc, urllib.error.HTTPError) and exc.code in (400, 413, 422)


def _retryable(exc: Exception) -> bool:
    if isinstance(exc, urllib.error.HTTPError):
        return exc.code == 429 or exc.code >= 500
    return isinstance(exc, (OSError, http.client.HTTPException))


def _describe(exc: Exception) -> str:
    if isinstance(exc, urllib.error.HTTPError):
        return f"HTTP {exc.code}"
    return f"{type(exc).__name__}: {str(exc)[:120]}"
