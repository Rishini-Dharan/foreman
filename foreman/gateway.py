"""LLM gateway: one `complete()` over several OpenAI-compatible providers.

Fallback order, per-provider retries with jittered backoff, a circuit breaker,
a response cache, and a cost/latency log for every attempt.
"""

from __future__ import annotations

import copy
import hashlib
import http.client
import json
import os
import random
import time
import urllib.error
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from .config import env_number
from .fetch import send
from .redact import redact_secrets
from .store import Store


@dataclass
class Provider:
    name: str
    base_url: str
    key_env: str
    model: str
    usd_per_mtok_in: float = 0.0
    usd_per_mtok_out: float = 0.0
    key_optional: bool = False  # a local server often has no key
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


def _custom() -> list[Provider]:
    """Any OpenAI-compatible server, e.g. Ollama at http://localhost:11434/v1. Tried first."""
    url = os.environ.get("FOREMAN_LLM_BASE_URL", "").strip().rstrip("/")
    if not url:
        return []
    model = os.environ.get("FOREMAN_LLM_MODEL", "").strip() or "default"
    return [Provider("custom", url, "FOREMAN_LLM_API_KEY", model, key_optional=True)]


def _priced(name: str, url: str, key_env: str, model_env: str, model: str, *usd: float) -> Provider:
    """A provider whose model can be overridden; the prices belong to the default model only."""
    chosen = os.environ.get(model_env, "").strip() or model
    usd_in, usd_out = usd if usd and chosen == model else (0.0, 0.0)
    return Provider(name, url, key_env, chosen, usd_in, usd_out)


DEFAULT_PROVIDERS = [
    *_custom(),
    _priced(
        "groq",
        "https://api.groq.com/openai/v1",
        "GROQ_API_KEY",
        "FOREMAN_GROQ_MODEL",
        "llama-3.3-70b-versatile",
        0.59,
        0.79,
    ),
    _openrouter(os.environ.get("FOREMAN_OPENROUTER_MODEL") or "openai/gpt-4o-mini"),
    _priced(
        "openai",
        "https://api.openai.com/v1",
        "OPENAI_API_KEY",
        "FOREMAN_OPENAI_MODEL",
        "gpt-4o-mini",
        0.15,
        0.60,
    ),
]


class NoProviderError(RuntimeError):
    pass


class EmptyReply(ValueError):
    """No text and no tool call. Often gone on the next try."""


def _http_post(url: str, body: dict, key: str, timeout: float) -> dict:
    reply = send(
        url,
        data=json.dumps(body).encode(),
        method="POST",
        headers={
            **({"Authorization": f"Bearer {key}"} if key else {}),
            "Content-Type": "application/json",
            "X-Title": "foreman",
        },
        timeout=timeout,
    )
    return json.loads(reply)


# Room for a long answer, but not for a model that never stops. 0 leaves the limit to the
# provider, for models that refuse `max_tokens`.
MAX_TOKENS = "8192"
CUT_OFF = "[cut off: the model reached its output limit; raise FOREMAN_MAX_TOKENS]"


class Gateway:
    BREAK_AFTER = 3
    BREAK_FOR_S = 60.0

    def __init__(
        self,
        store: Store,
        providers: list[Provider] | None = None,
        post: Callable[..., dict] = _http_post,
        retries: int = 2,
        timeout: float = 60.0,
        cache_ttl_s: float = 3600.0,
        sleep: Callable[[float], object] = time.sleep,
    ) -> None:
        self.store = store
        self.providers = providers if providers is not None else DEFAULT_PROVIDERS
        self.post, self.retries, self.timeout = post, retries, timeout
        self.cache_ttl_s, self.sleep = cache_ttl_s, sleep
        self.max_tokens = env_number("FOREMAN_MAX_TOKENS", MAX_TOKENS, int)
        self.run_id: str | None = None

    def for_run(self, run_id: str) -> Gateway:
        """This gateway with its costs logged to a run, for code that passes no run id."""
        other = copy.copy(self)
        other.run_id = run_id
        return other

    def available(self) -> list[Provider]:
        return [p for p in self.providers if p.key or p.key_optional]

    def complete(
        self,
        messages: list[dict],
        tools: list[dict] | None = None,
        temperature: float = 0.2,
        use_cache: bool = True,
        run_id: str | None = None,
    ) -> dict:
        """Return the assistant message dict ({"content":..., "tool_calls":[...]})."""
        run_id = run_id or self.run_id
        live = self.available()
        asked = [
            messages,
            tools,
            temperature,
            self.max_tokens,
            [(p.base_url, p.model) for p in live],  # another model gives another answer
        ]
        key = hashlib.sha256(json.dumps(asked, sort_keys=True).encode()).hexdigest()
        if use_cache and (hit := self.store.cache_get(key, self.cache_ttl_s)):
            self.store.log_call(run_id, provider="cache", model="", ok=1, latency_ms=0, cached=1)
            return hit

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
                if self.max_tokens > 0:
                    body["max_tokens"] = self.max_tokens
                t0 = time.perf_counter()
                usage: dict = {}
                try:
                    reply = self.post(f"{p.base_url}/chat/completions", body, p.key, self.timeout)
                    usage = _usage(reply)
                    choice = reply["choices"][0]
                    msg = choice["message"]
                    if not isinstance(msg, dict):
                        raise ValueError("response has no message")
                    if msg.get("refusal") and not msg.get("content"):
                        msg = {**msg, "content": msg["refusal"]}
                    if (
                        not str(msg.get("content") or "").strip()
                        and not msg.get("tool_calls")
                        and choice.get("finish_reason") != "length"  # gets a note below
                    ):
                        raise EmptyReply("the model sent an empty reply")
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
                        **(_spent(p, usage) if usage else {}),  # an unusable reply is charged too
                        error=err,
                    )
                    errors.append(f"{p.name}: {err}")
                    rejected = _request_rejected(exc)
                    if not _retryable(exc) or attempt == self.retries:
                        break
                    self.sleep(min(8, 0.5 * 2**attempt) * random.uniform(0.5, 1.5))
                    continue
                self.store.log_call(
                    run_id,
                    provider=p.name,
                    model=p.model,
                    ok=1,
                    cached=0,
                    latency_ms=(time.perf_counter() - t0) * 1000,
                    **_spent(p, usage),
                )
                p.failures = 0
                if choice.get("finish_reason") == "length" and not msg.get("tool_calls"):
                    # Cut-off tool arguments are no valid JSON, which the agent handles.
                    return {**msg, "content": f"{msg.get('content') or ''}\n\n{CUT_OFF}"}
                if use_cache and not msg.get("tool_calls"):
                    self.store.cache_put(key, msg)
                return msg
            if rejected:
                continue  # the provider is healthy; do not count this towards the breaker
            p.failures += 1
            if p.failures >= self.BREAK_AFTER:
                p.open_until = time.time() + self.BREAK_FOR_S
        raise NoProviderError("all providers failed: " + "; ".join(errors))


def _usage(reply: Any) -> dict:
    usage = reply.get("usage") if isinstance(reply, dict) else None
    return usage if isinstance(usage, dict) else {}


def _spent(p: Provider, usage: dict) -> dict[str, Any]:
    """Tokens and cost for the log."""
    pin, pout = usage.get("prompt_tokens") or 0, usage.get("completion_tokens") or 0
    cost = _cost(p, usage, pin, pout)
    return {"prompt_tokens": pin, "completion_tokens": pout, "cost_usd": cost}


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
    return isinstance(exc, (OSError, http.client.HTTPException, EmptyReply))


def _reason(exc: urllib.error.HTTPError) -> str:
    """What the provider says is wrong, from {"error": {"message": ...}}; else nothing."""
    try:
        with exc:
            why = str(json.loads(exc.read(20_000))["error"]["message"])
    except (OSError, http.client.HTTPException, ValueError, KeyError, TypeError, AttributeError):
        return ""
    hint = " (FOREMAN_MAX_TOKENS=0 stops sending it)" if "max_tokens" in why else ""
    return f": {redact_secrets(' '.join(why.split()))[:200]}{hint}"


def _describe(exc: Exception) -> str:
    if isinstance(exc, urllib.error.HTTPError):
        why = f": {exc.reason}" if 300 <= exc.code < 400 else _reason(exc)  # see fetch.py
        return f"HTTP {exc.code}{why}"
    return f"{type(exc).__name__}: {str(exc)[:120]}"
