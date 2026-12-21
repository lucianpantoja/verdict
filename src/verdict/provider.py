"""Calls to an OpenAI-compatible provider, and how each response maps to an outcome."""

import asyncio
from datetime import timedelta

import httpx

from verdict.cache_key import cache_key
from verdict.queue import ClaimedTask
from verdict.retry_policy import Outcome, Permanent, Retryable, Succeeded
from verdict.worker import Call


def retry_after(response: httpx.Response) -> timedelta | None:
    """The `Retry-After` header in seconds, if present and numeric."""
    value = response.headers.get("retry-after")
    if value is None or not value.isdigit():
        return None
    return timedelta(seconds=int(value))


def classify(response: httpx.Response) -> Outcome:
    status = response.status_code
    if status == 200:
        try:
            return Succeeded(response.json())
        except ValueError:  # a 200 with a broken body: the infrastructure failed, not the model
            return Retryable("invalid response body", http_status=status)
    if status == 429:
        return Retryable(
            "http 429", consume_attempt=False, retry_after=retry_after(response), http_status=status
        )
    if status >= 500:
        return Retryable(f"http {status}", http_status=status)
    return Permanent(f"http {status}", http_status=status)


def provider_call(client: httpx.AsyncClient, *, timeout: timedelta) -> Call:
    """A `Call` that sends the task's request body to `/v1/chat/completions`, giving up after
    `timeout`. The body was rendered when the run was created (`experiment.start_run`).

    The cache key goes as `Idempotency-Key`: a provider that honors it bills a repeated request
    once (ADR 0003). Others ignore the header.
    """

    async def call(task: ClaimedTask) -> Outcome:
        if task.request is None:
            return Permanent("no request body")
        headers = {"Idempotency-Key": cache_key(task.request, sample_index=task.sample_index)}
        try:
            async with asyncio.timeout(timeout.total_seconds()):
                response = await client.post(
                    "/v1/chat/completions", json=task.request, headers=headers
                )
        except TimeoutError:
            return Retryable("timeout")
        except httpx.TransportError as exc:
            return Retryable(f"transport: {type(exc).__name__}")
        return classify(response)

    return call
