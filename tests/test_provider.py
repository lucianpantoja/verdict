import asyncio
from dataclasses import replace
from datetime import timedelta
from uuid import uuid4

import httpx
import pytest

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
    request=BODY,
)


async def outcome_with(task: ClaimedTask = TASK, **faults: object):
    app = create_app(faults=FaultConfig(**faults))
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://mock") as client:
        call = provider_call(client, timeout=timedelta(seconds=0.2))
        return await call(task)


async def test_a_200_is_a_success() -> None:
    assert await outcome_with() == Succeeded()


async def test_a_5xx_is_retryable() -> None:
    outcome = await outcome_with(server_error_rate=1)
    assert isinstance(outcome, Retryable) and outcome.consume_attempt


async def test_a_429_is_retryable_without_consuming_an_attempt() -> None:
    outcome = await outcome_with(rate_limit_rate=1, retry_after_seconds=3)
    assert outcome == Retryable("http 429", consume_attempt=False, retry_after=timedelta(seconds=3))


async def test_a_call_that_hangs_times_out() -> None:
    async with asyncio.timeout(2):
        outcome = await outcome_with(timeout_rate=1, hang_seconds=5)
    assert outcome == Retryable("timeout")


def test_other_4xx_are_permanent() -> None:
    assert classify(httpx.Response(400)) == Permanent("http 400")


async def test_a_task_without_a_request_body_is_permanent() -> None:
    assert await outcome_with(replace(TASK, request=None)) == Permanent("no request body")
