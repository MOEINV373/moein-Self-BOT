import httpx
import pytest

from ai_client import AIClient, WorkerError

BASE = "https://example.workers.dev/chat"


def make_client(handler, **kwargs):
    return AIClient(BASE, "tok", transport=httpx.MockTransport(handler), **kwargs)


def ok_handler(request):
    return httpx.Response(200, json={"reply": "hello", "model": "m", "tokens": 12})


async def test_ask_returns_reply():
    async with make_client(ok_handler) as client:
        reply = await client.ask(1, "moein", "hi")
    assert reply.text == "hello"
    assert reply.model == "m"
    assert reply.tokens == 12


async def test_ask_sends_bearer_and_body():
    seen = {}

    def handler(request):
        seen["auth"] = request.headers.get("authorization")
        seen["body"] = request.read()
        return httpx.Response(200, json={"reply": "ok", "model": "m", "tokens": 0})

    async with make_client(handler) as client:
        await client.ask(42, "moein", "hello there")

    assert seen["auth"] == "Bearer tok"
    assert b'"user_id":42' in seen["body"]
    assert b'"text":"hello there"' in seen["body"]


async def test_401_raises_auth_and_does_not_retry():
    calls = []

    def handler(request):
        calls.append(1)
        return httpx.Response(401, json={"error": "unauthorized"})

    async with make_client(handler) as client:
        with pytest.raises(WorkerError) as exc:
            await client.ask(1, None, "hi")

    assert exc.value.kind == "auth"
    assert len(calls) == 1


async def test_429_raises_throttled_and_does_not_retry():
    calls = []

    def handler(request):
        calls.append(1)
        return httpx.Response(429, json={"error": "rate limited"})

    async with make_client(handler) as client:
        with pytest.raises(WorkerError) as exc:
            await client.ask(1, None, "hi")

    assert exc.value.kind == "throttled"
    assert len(calls) == 1


async def test_500_retries_three_times_then_raises_upstream():
    calls = []

    def handler(request):
        calls.append(1)
        return httpx.Response(500, json={"error": "boom"})

    async with make_client(handler, backoff=0.0) as client:
        with pytest.raises(WorkerError) as exc:
            await client.ask(1, None, "hi")

    assert exc.value.kind == "upstream"
    assert len(calls) == 3


async def test_retry_succeeds_after_transient_failure():
    calls = []

    def handler(request):
        calls.append(1)
        if len(calls) < 3:
            return httpx.Response(503)
        return httpx.Response(200, json={"reply": "recovered", "model": "m", "tokens": 1})

    async with make_client(handler, backoff=0.0) as client:
        reply = await client.ask(1, None, "hi")

    assert reply.text == "recovered"
    assert len(calls) == 3


async def test_timeout_raises_network_and_retries():
    calls = []

    def handler(request):
        calls.append(1)
        raise httpx.ConnectTimeout("timed out")

    async with make_client(handler, backoff=0.0) as client:
        with pytest.raises(WorkerError) as exc:
            await client.ask(1, None, "hi")

    assert exc.value.kind == "network"
    assert len(calls) == 3


async def test_empty_reply_is_an_error_not_an_answer():
    def handler(request):
        return httpx.Response(200, json={"reply": "   ", "model": "m", "tokens": 0})

    async with make_client(handler, backoff=0.0) as client:
        with pytest.raises(WorkerError) as exc:
            await client.ask(1, None, "hi")

    assert exc.value.kind == "upstream"


async def test_malformed_json_raises_upstream():
    async with make_client(lambda r: httpx.Response(200, text="not json"), backoff=0.0) as client:
        with pytest.raises(WorkerError) as exc:
            await client.ask(1, None, "hi")

    assert exc.value.kind == "upstream"


async def test_error_message_never_contains_the_token():
    async with make_client(lambda r: httpx.Response(401, json={"error": "x"})) as client:
        with pytest.raises(WorkerError) as exc:
            await client.ask(1, None, "hi")

    assert "tok" not in str(exc.value)
    assert "token" not in str(exc.value)


async def test_context_manager_closes_client():
    async with make_client(ok_handler) as client:
        await client.ask(1, None, "hi")
    assert client._client.is_closed


def raw_json_handler(body: bytes):
    """A handler returning an exact body, for payloads httpx cannot encode.

    httpx refuses to serialize inf into a response, so a non-finite token
    count can only be produced as raw bytes. The literal is valid to Python's
    json module, which is the parser this client is up against.
    """

    def handler(request):
        return httpx.Response(200, content=body, headers={"content-type": "application/json"})

    return handler


async def test_non_finite_token_count_raises_upstream_not_overflow_error():
    async with make_client(raw_json_handler(b'{"reply":"ok","model":"m","tokens":Infinity}'), backoff=0.0) as client:
        with pytest.raises(WorkerError) as exc:
            await client.ask(1, None, "hi")

    assert exc.value.kind == "upstream"


async def test_three_xx_reports_its_status_instead_of_a_malformed_body():
    calls = []

    def handler(request):
        calls.append(1)
        return httpx.Response(302, headers={"location": "/chat"})

    async with make_client(handler, backoff=0.0) as client:
        with pytest.raises(WorkerError) as exc:
            await client.ask(1, None, "hi")

    assert exc.value.kind == "upstream"
    assert "302" in str(exc.value)
    assert len(calls) == 3


async def test_four_xx_reports_its_status_and_is_retried():
    calls = []

    def handler(request):
        calls.append(1)
        return httpx.Response(404, json={"error": "not found"})

    async with make_client(handler, backoff=0.0) as client:
        with pytest.raises(WorkerError) as exc:
            await client.ask(1, None, "hi")

    assert exc.value.kind == "upstream"
    assert "404" in str(exc.value)
    assert len(calls) == 3
