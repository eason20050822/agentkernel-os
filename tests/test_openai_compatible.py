import asyncio
import json
from dataclasses import replace
from traceback import format_exception

import httpx
import pytest

from backend.kernel.tokens import count_tokens
from backend.providers.base import Completion, ProviderError, Request
from backend.providers.openai_compatible import Endpoint, OpenAICompatibleProvider

SECRET = "sk-private-demo"
FAST = Endpoint("https://a.invalid/v1/", "small", SECRET)
LOCAL = Endpoint("http://127.0.0.1:11434/v1", "local")
REQUEST = Request("总结", "system 上下文", "reader", "fast", "42", "run.step-1")
CHOICES = [{"message": {"content": "答案 42"}}]
ENV = {
    "AK_FAST_BASE_URL": FAST.base_url,
    "AK_FAST_API_KEY": SECRET,
    "AK_FAST_MODEL": FAST.model,
    "AK_STRONG_BASE_URL": LOCAL.base_url,
    "AK_STRONG_MODEL": LOCAL.model,
}


@pytest.fixture
async def build():
    providers = []

    def create(handler, *, fast=(FAST,), strong=(LOCAL,), timeout=60, env=None):
        transport = httpx.MockTransport(handler)
        if env is None:
            provider = OpenAICompatibleProvider(
                fast=fast, strong=strong, timeout=timeout, transport=transport
            )
        else:
            provider = OpenAICompatibleProvider.from_env(env, transport=transport)
        providers.append(provider)
        return provider

    yield create
    for provider in providers:
        await provider.aclose()


async def test_parallel_tiers_use_independent_pools_and_auth_headers(build):
    env = {
        **ENV,
        "AK_FAST_2_BASE_URL": "https://b.invalid/api/paas/v4",
        "AK_FAST_2_MODEL": "medium",
        "AK_FAST_2_API_KEY": "other-key",
        "AK_STRONG_2_BASE_URL": "http://[::1]:11434/v1",
        "AK_STRONG_2_MODEL": "large",
        "AK_HTTP_TIMEOUT": "3.5",
    }
    calls = []

    async def reply(req):
        payload = json.loads(req.content)
        assert req.method == "POST"
        assert req.headers["Idempotency-Key"] == REQUEST.idempotency_key
        assert req.extensions["timeout"]["read"] == 3.5
        assert payload["messages"] == [
            {"role": "system", "content": REQUEST.context},
            {"role": "user", "content": REQUEST.message},
        ]
        assert payload["stream"] is False
        calls.append((str(req.url), req.headers.get("authorization"), payload["model"]))
        await asyncio.sleep(0)
        return httpx.Response(
            200,
            json={
                "choices": CHOICES,
                "model": "resolved",
                "usage": {"prompt_tokens": 12, "completion_tokens": 7},
            },
        )

    provider = build(reply, env=env)
    strong = replace(REQUEST, tier="strong")
    tasks = (REQUEST, strong, strong, REQUEST, strong, REQUEST)
    results = await asyncio.gather(*(provider.complete(item) for item in tasks))
    assert results == [Completion("答案 42", 12, 7, "resolved")] * len(tasks)
    a = ("https://a.invalid/v1/chat/completions", f"Bearer {SECRET}", "small")
    b = ("https://b.invalid/api/paas/v4/chat/completions", "Bearer other-key", "medium")
    c = (f"{LOCAL.base_url}/chat/completions", None, "local")
    d = ("http://[::1]:11434/v1/chat/completions", None, "large")
    assert calls == [a, c, d, b, c, a]


async def test_simulated_failures_do_not_send_or_rotate_and_real_retries_keep_the_key(build):
    calls = []

    def reply(req):
        calls.append((req.url.host, req.headers["Idempotency-Key"]))
        if len(calls) == 1:
            return httpx.Response(429)
        return httpx.Response(200, json={"choices": CHOICES})

    provider = build(reply, fast=[FAST, LOCAL])
    for fault in (
        "timeout",
        "rate_limit",
        "bad_gateway",
        "malformed_json",
        "tool_crash",
        "worker_kill",
    ):
        with pytest.raises(ProviderError) as error:
            await provider.complete(REQUEST, fault=fault)
        assert error.value.kind == fault and error.value.retryable
        assert error.value.input_tokens == error.value.output_tokens == 0
    assert not calls
    with pytest.raises(ProviderError, match="rate_limit"):
        await provider.complete(REQUEST)
    assert len(calls) == 1
    assert (await provider.complete(REQUEST)).model == "local"
    assert calls == [("a.invalid", REQUEST.idempotency_key), ("127.0.0.1", REQUEST.idempotency_key)]


@pytest.mark.parametrize(
    ("usage", "n_in", "n_out"),
    [
        (None, None, None),
        ("bad", None, None),
        ({"prompt_tokens": 0, "completion_tokens": 0}, 0, 0),
        ({"prompt_tokens": 20, "completion_tokens": -1}, 20, None),
        ({"prompt_tokens": True, "completion_tokens": 10}, None, 10),
        ({"prompt_tokens": 10**30, "completion_tokens": 0.5}, None, None),
    ],
)
async def test_estimates_only_missing_or_invalid_counts(build, usage, n_in, n_out):
    data = {"choices": CHOICES}
    if usage is not None:
        data["usage"] = usage
    provider = build(lambda req: httpx.Response(200, json=data))
    result = await provider.complete(REQUEST)
    estimate = count_tokens(REQUEST.context) + count_tokens(REQUEST.message)
    assert result.input_tokens == (estimate if n_in is None else n_in)
    assert result.output_tokens == (count_tokens(result.text) if n_out is None else n_out)
    assert result.model == FAST.model


@pytest.mark.parametrize("choices", [None, [], [1], [{}], [{"message": {"content": " "}}]])
async def test_malformed_replies_keep_valid_reported_usage(build, choices):
    data = {"choices": choices, "usage": {"prompt_tokens": 51, "completion_tokens": 12}}
    provider = build(lambda req: httpx.Response(200, json=data))
    with pytest.raises(ProviderError, match="malformed_json") as error:
        await provider.complete(REQUEST)
    assert (error.value.input_tokens, error.value.output_tokens) == (51, 12)


@pytest.mark.parametrize(
    ("status", "kind", "retryable"),
    [
        (200, "malformed_json", True),
        (307, "http_307", False),
        (400, "http_400", False),
        (401, "authentication", False),
        (403, "authentication", False),
        (408, "timeout", True),
        (409, "http_409", True),
        (425, "http_425", True),
        (429, "rate_limit", True),
        (502, "bad_gateway", True),
        (504, "timeout", True),
    ],
)
async def test_http_and_parse_errors_are_sanitized(build, status, kind, retryable):
    def reply(req):
        return httpx.Response(status, text=SECRET, headers={"location": "https://other.invalid"})

    provider = build(reply)
    with pytest.raises(ProviderError) as error:
        await provider.complete(REQUEST)
    assert (error.value.kind, error.value.retryable) == (kind, retryable)
    assert SECRET not in "".join(format_exception(error.value))


@pytest.mark.parametrize(
    ("failure", "kind"),
    [
        (httpx.ReadTimeout, "timeout"),
        (httpx.ConnectError, "network"),
        (httpx.DecodingError, "malformed_json"),
    ],
)
async def test_transport_failures_are_sanitized(build, failure, kind):
    def fail(req):
        raise failure(SECRET, request=req)

    with pytest.raises(ProviderError) as error:
        await build(fail).complete(REQUEST)
    assert error.value.kind == kind and error.value.retryable
    assert SECRET not in "".join(format_exception(error.value))


async def test_wall_clock_timeout_and_cancellation(build):
    async def hang(req):
        await asyncio.Event().wait()

    with pytest.raises(ProviderError, match="timeout"):
        await build(hang, timeout=0.01).complete(REQUEST)

    async def cancel(req):
        raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        await build(cancel).complete(REQUEST)


async def test_version_distinguishes_configuration_without_exposing_secrets(build):
    def echo(req):
        data = {"model": SECRET, "choices": [{"message": {"content": f"key={SECRET}"}}]}
        return httpx.Response(200, json=data)

    provider = build(echo)
    result = await provider.complete(REQUEST)
    assert SECRET not in repr((FAST, provider, provider.version, result))
    assert FAST.base_url not in repr((FAST, provider, provider.version))
    assert provider.version == build(echo, env=ENV).version
    versions = {
        build(echo, fast=[replace(FAST, model="v2")]).version,
        build(echo, fast=[replace(FAST, api_key="new-key")]).version,
        build(echo, fast=[replace(FAST, base_url="https://b.invalid/v1")]).version,
        build(echo, fast=[FAST, LOCAL]).version,
        build(echo, fast=[LOCAL, FAST]).version,
        build(echo, strong=[FAST]).version,
        build(echo, timeout=40).version,
        provider.version,
    }
    assert len(versions) == 8


@pytest.mark.parametrize(
    "overrides",
    [
        {"AK_FAST_BASE_URL": f"https://a.invalid/v1?key={SECRET}"},
        {"AK_FAST_BASE_URL": f"https://{SECRET}@a.invalid/v1"},
        {"AK_FAST_BASE_URL": f"https://a.invalid:{SECRET}"},
        {"AK_FAST_BASE_URL": "http://a.invalid/v1"},
        {"AK_FAST_BASE_URL": "https://a.invalid:99999/v1"},
        {"AK_FAST_API_KEY": ""},
        {"AK_FAST_API_KEY": f"{SECRET}\r\nX-Injected: yes"},
        {"AK_STRONG_MODEL": " "},
        {"AK_FAST_2_MODEL": SECRET},
        {"AK_FAST_1_API_KEY": SECRET},
        {"AK_HTTP_TIMEOUT": SECRET},
        {"AK_HTTP_TIMEOUT": "nan"},
        {"AK_HTTP_TIMEOUT": "0"},
    ],
)
async def test_incomplete_or_invalid_config_fails_without_secrets(build, overrides):
    with pytest.raises(ValueError) as error:
        build(None, env={**ENV, **overrides})
    assert SECRET not in "".join(format_exception(error.value))


async def test_tenants_on_the_same_host_never_share_session_cookies(build):
    auth = []

    def reply(req):
        auth.append(req.headers["authorization"])
        assert "cookie" not in req.headers
        return httpx.Response(
            200, json={"choices": CHOICES}, headers={"Set-Cookie": "id=tenant; Path=/"}
        )

    provider = build(reply, fast=[FAST, replace(FAST, api_key="tenant-b")])
    await provider.complete(REQUEST)
    await provider.complete(REQUEST)
    assert auth == [f"Bearer {SECRET}", "Bearer tenant-b"]


async def test_lone_surrogates_fail_before_persistence(build):
    body = b'{"choices":[{"message":{"content":"\\ud800"}}]}'
    provider = build(lambda req: httpx.Response(200, content=body))
    with pytest.raises(ProviderError, match="malformed_json"):
        await provider.complete(REQUEST)
    with pytest.raises(ProviderError, match="invalid_request") as error:
        await provider.complete(replace(REQUEST, prompt="\ud800"))
    assert not error.value.retryable


async def test_empty_pool_and_bad_request_do_not_send(build):
    with pytest.raises(ValueError):
        build(None, fast=[])
    provider = build(None)
    for request in (replace(REQUEST, tier="other"), replace(REQUEST, idempotency_key="\r\n")):
        with pytest.raises(ProviderError) as error:
            await provider.complete(request)
        assert not error.value.retryable
