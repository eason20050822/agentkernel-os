"""Async Chat Completions pools. The kernel owns retries and circuit breaking."""

from __future__ import annotations

import asyncio
import json
import os
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from hashlib import sha256
from ipaddress import ip_address
from itertools import cycle
from math import isfinite

import httpx

from ..kernel.tokens import count_tokens
from ..models import Fault
from .base import Completion, ProviderError, Request


def _valid_text(value: object) -> bool:
    # Escaped lone surrogates survive JSON decoding but cannot be persisted as UTF-8.
    return (
        isinstance(value, str) and bool(value.strip()) and not re.search(r"[\ud800-\udfff]", value)
    )


def _local(host: str) -> bool:
    try:
        return ip_address(host).is_loopback
    except ValueError:
        return host.rstrip(".") == "localhost"


@dataclass(frozen=True, slots=True)
class Endpoint:
    """Base URL includes the API version path. Keep credentials out of URL logs."""

    base_url: str = field(repr=False)
    model: str
    api_key: str = field(default="", repr=False)

    def __post_init__(self) -> None:
        try:
            url = httpx.URL(self.base_url)
        except (httpx.InvalidURL, ValueError):
            raise ValueError("invalid base URL") from None
        if (
            not url.host
            or url.scheme not in ("http", "https")
            or url.userinfo
            or (url.port is not None and not 1 <= url.port <= 65535)
            or "?" in self.base_url
            or "#" in self.base_url
        ):
            raise ValueError("expected an HTTP(S) base URL without credentials, query or fragment")
        if not _local(url.host) and (url.scheme != "https" or not self.api_key):
            raise ValueError("remote endpoints require HTTPS and an API key")
        if self.api_key and not re.fullmatch(r"[!-~]+", self.api_key):
            raise ValueError("invalid API key")
        if not _valid_text(self.model):
            raise ValueError("missing or invalid model")


def _read_pool(env: Mapping[str, str], tier: str) -> list[Endpoint]:
    root = f"AK_{tier}"
    pattern = re.compile(rf"{root}_(\d+)_(?:BASE_URL|MODEL|API_KEY)")
    indices = {
        int(match[1])
        for name, value in env.items()
        if (match := pattern.fullmatch(name)) and value.strip()
    }
    if indices and min(indices) < 2:
        raise ValueError(f"number extra {root} endpoints from 2")
    pool = []
    for prefix in [root, *(f"{root}_{i}" for i in sorted(indices))]:
        try:
            pool.append(
                Endpoint(
                    env.get(f"{prefix}_BASE_URL", "").strip(),
                    env.get(f"{prefix}_MODEL", "").strip(),
                    env.get(f"{prefix}_API_KEY", "").strip(),
                )
            )
        except ValueError as error:
            raise ValueError(f"{prefix} configuration failed ({error})") from None
    return pool


def _status_error(status: int) -> ProviderError:
    if status == 429:
        return ProviderError("rate_limit")
    if status in (408, 504):
        return ProviderError("timeout")
    if status >= 500:
        return ProviderError("bad_gateway")
    if status in (401, 403):
        return ProviderError("authentication", retryable=False)
    return ProviderError(f"http_{status}", retryable=status in (409, 425))


def _completion(response: httpx.Response, request: Request, endpoint: Endpoint) -> Completion:
    if not response.is_success:
        raise _status_error(response.status_code)
    try:
        data = response.json()
    except (ValueError, RecursionError):
        raise ProviderError("malformed_json") from None

    usage = data.get("usage") if isinstance(data, dict) else None

    def tokens(name: str) -> int | None:
        value = usage.get(name) if isinstance(usage, dict) else None
        return value if type(value) is int and 0 <= value < 2**31 else None

    input_tokens = tokens("prompt_tokens")
    output_tokens = tokens("completion_tokens")
    try:
        text = data["choices"][0]["message"]["content"]
    except (TypeError, KeyError, IndexError):
        text = None
    if not _valid_text(text):
        raise ProviderError(
            "malformed_json", input_tokens=input_tokens or 0, output_tokens=output_tokens or 0
        )

    if input_tokens is None:
        input_tokens = count_tokens(request.context) + count_tokens(request.message)
    if output_tokens is None:
        output_tokens = count_tokens(text)
    model = data.get("model")
    if not _valid_text(model):
        model = endpoint.model
    if endpoint.api_key:
        text = text.replace(endpoint.api_key, "[REDACTED]")
        model = model.replace(endpoint.api_key, "[REDACTED]")
    return Completion(text, input_tokens, output_tokens, model)


class OpenAICompatibleProvider:
    """One cycle per tier, one HTTP attempt per call, shared connection pool."""

    def __init__(
        self,
        *,
        fast: Sequence[Endpoint],
        strong: Sequence[Endpoint],
        timeout: float = 60.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        if not fast or not strong:
            raise ValueError("both fast and strong need at least one endpoint")
        if type(timeout) not in (float, int) or not isfinite(timeout) or timeout <= 0:
            raise ValueError("AK_HTTP_TIMEOUT must be finite and positive")
        self._timeout = float(timeout)
        pools = {"fast": tuple(fast), "strong": tuple(strong)}
        self._pools = {tier: cycle(pool) for tier, pool in pools.items()}
        # Distinguish tenants, model changes and pool order without publishing credentials.
        config = {
            tier: [(ep.base_url.rstrip("/"), ep.model, ep.api_key) for ep in pool]
            for tier, pool in pools.items()
        }
        digest = sha256(json.dumps([config, self._timeout]).encode()).hexdigest()
        self.version = f"openai-compatible-v1-{digest[:32]}"
        self._client = httpx.AsyncClient(timeout=timeout, transport=transport, trust_env=False)

    @classmethod
    def from_env(
        cls,
        env: Mapping[str, str] | None = None,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> OpenAICompatibleProvider:
        """Read AK_{FAST,STRONG}[_2,...]_{BASE_URL,MODEL,API_KEY} from an existing mapping."""
        env = os.environ if env is None else env
        try:
            timeout = float(env.get("AK_HTTP_TIMEOUT", "60"))
        except ValueError:
            raise ValueError("invalid AK_HTTP_TIMEOUT") from None
        return cls(
            fast=_read_pool(env, "FAST"),
            strong=_read_pool(env, "STRONG"),
            timeout=timeout,
            transport=transport,
        )

    async def complete(self, request: Request, *, fault: Fault | None = None) -> Completion:
        if fault is not None:
            raise ProviderError(fault)
        if request.tier not in self._pools:
            raise ProviderError("invalid_tier", retryable=False)
        if not re.fullmatch(r"[!-~]+", request.idempotency_key):
            raise ProviderError("invalid_idempotency_key", retryable=False)
        # No await between selecting and advancing the round-robin cursor.
        endpoint = next(self._pools[request.tier])
        headers = {"Idempotency-Key": request.idempotency_key}
        if endpoint.api_key:
            headers["Authorization"] = f"Bearer {endpoint.api_key}"
        payload = {
            "model": endpoint.model,
            "messages": [
                {"role": "system", "content": request.context},
                {"role": "user", "content": request.message},
            ],
            "stream": False,
        }
        try:
            outbound = self._client.build_request(
                "POST",
                endpoint.base_url.rstrip("/") + "/chat/completions",
                headers=headers,
                json=payload,
            )
            # API-key tenants can share a host. Never reuse another account's cookies.
            outbound.headers.pop("cookie", None)
            response = await asyncio.wait_for(self._client.send(outbound), timeout=self._timeout)
        except (httpx.InvalidURL, UnicodeEncodeError):
            raise ProviderError("invalid_request", retryable=False) from None
        except (httpx.TimeoutException, asyncio.TimeoutError):
            raise ProviderError("timeout") from None
        except httpx.DecodingError:
            raise ProviderError("malformed_json") from None
        except httpx.RequestError:
            raise ProviderError("network") from None
        return _completion(response, request, endpoint)

    async def aclose(self) -> None:
        await self._client.aclose()
