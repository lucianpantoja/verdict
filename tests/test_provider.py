import asyncio
from dataclasses import replace
from datetime import timedelta
from uuid import uuid4

import httpx
import pytest

from verdict.cache_key import cache_key
from verdict.mock_provider.app import create_app
from verdict.mock_provider.faults import FaultConfig
from verdict.provider import classify, provider_call
from verdict.queue import ClaimedTask
from verdict.retry_policy import Permanent, Retryable, Succeeded

pytestmark = pytest.mark.anyio

BODY = {"model": "mock-a", "messages": [{"role": "user", "content": "q"}], "max_tokens": 8}
TASK = ClaimedTask(
    id=1,
    run_id=uuid4(),
    item_index=0,
    variant="a",
    sample_index=0,
    claim_count=1,
    attempts=0,
    worker_id="w1",
    request=BODY,
)


async def outcome_with(task: ClaimedTask = TASK, **faults: object):
    app = create_app(faults=FaultConfig(**faults))
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://mock") as client:
        call = provider_call(client, timeout=timedelta(seconds=0.2))
        return await call(task)


async def test_a_200_is_a_success_with_the_response_body() -> None:
    outcome = await outcome_with()

    assert isinstance(outcome, Succeeded)
    assert outcome.response["choices"][0]["message"]["role"] == "assistant"


async def test_the_cache_key_is_sent_as_the_idempotency_key() -> None:
    sent: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(200, json={})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="http://p") as c:
        await provider_call(c, timeout=timedelta(seconds=1))(TASK)

    [request] = sent
    assert request.headers["idempotency-key"] == cache_key(BODY, sample_index=0)


async def test_a_5xx_is_retryable() -> None:
    outcome = await outcome_with(server_error_rate=1)
    assert isinstance(outcome, Retryable) and outcome.consume_attempt
    assert outcome.http_status is not None and outcome.http_status >= 500


async def test_a_429_is_retryable_without_consuming_an_attempt() -> None:
    outcome = await outcome_with(rate_limit_rate=1, retry_after_seconds=3)
    assert outcome == Retryable(
        "http 429", consume_attempt=False, retry_after=timedelta(seconds=3), http_status=429
    )


async def test_a_call_that_hangs_times_out() -> None:
    async with asyncio.timeout(2):
        outcome = await outcome_with(timeout_rate=1, hang_seconds=5)
    assert outcome == Retryable("timeout")


def test_a_200_with_a_broken_body_is_retryable() -> None:
    assert classify(httpx.Response(200, content=b"not json")) == Retryable(
        "invalid response body", http_status=200
    )


def test_other_4xx_are_permanent() -> None:
    assert classify(httpx.Response(400)) == Permanent("http 400", http_status=400)


async def test_a_task_without_a_request_body_is_permanent() -> None:
    assert await outcome_with(replace(TASK, request=None)) == Permanent("no request body")
