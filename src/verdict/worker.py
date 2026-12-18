"""The worker: run claimed tasks under a lease, then record what happened (SPEC §3, ADR 0002)."""

import asyncio
import contextlib
import random
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import timedelta

import psycopg

from verdict.cache import Busy, Hit, Reserved, reserve, store
from verdict.cache_key import cache_key
from verdict.queue import ClaimedTask, claim, complete, fail, fail_crash_loops, renew, retry
from verdict.retry_policy import (
    Complete,
    Decision,
    Fail,
    Outcome,
    Retry,
    RetryPolicy,
    Succeeded,
    decide,
)

Call = Callable[[ClaimedTask], Awaitable[Outcome]]


@dataclass(frozen=True)
class WorkerSettings:
    lease: timedelta = timedelta(seconds=30)
    heartbeat_interval: timedelta = timedelta(seconds=10)
    deadline_margin: timedelta = timedelta(seconds=2)
    max_lease_expiries: int = 5
    batch_size: int = 8
    idle_sleep: timedelta = timedelta(seconds=1)
    busy_delay: timedelta = timedelta(seconds=1)  # wait for a live owner of the same cache key (T7)
    retry: RetryPolicy = field(default_factory=RetryPolicy)


async def apply(conn: psycopg.AsyncConnection, task: ClaimedTask, decision: Decision) -> bool:
    """Write the decision as a fenced transition. False if this worker no longer owns the task."""
    match decision:
        case Complete():
            return await complete(conn, task)
        case Retry(delay=delay, consume_attempt=consume_attempt):
            return await retry(conn, task, delay=delay, consume_attempt=consume_attempt)
        case Fail(reason=reason):
            return await fail(conn, task, reason=reason)


async def run_task(
    conn: psycopg.AsyncConnection,
    task: ClaimedTask,
    call: Call,
    *,
    settings: WorkerSettings,
    rng: random.Random,
) -> Decision | None:
    """Run one claimed task while keeping its lease, then record the outcome.

    The response cache comes first (SPEC §4.3): a stored response completes the task at $0; a key
    another live task is calling defers this one without consuming an attempt (T7); otherwise this
    task reserves the key, calls the provider and stores the response before completing.

    Returns the decision that was recorded, or None if the lease was lost (the call is cancelled and
    its result, if any, discarded).
    """
    key = None
    if task.request is not None:  # runs created without request bodies skip the cache (tests)
        key = cache_key(task.request, sample_index=task.sample_index)
        match await reserve(conn, key, task):
            case Hit():
                return await _record(conn, task, Complete())
            case Busy():
                jitter = 0.5 + rng.random()  # spread the retries of tasks waiting on one key
                return await _record(conn, task, Retry(settings.busy_delay * jitter, False))
            case Reserved():
                pass

    loop = asyncio.get_running_loop()
    valid_for = (settings.lease - settings.deadline_margin).total_seconds()
    lost = False

    async def heartbeat(call_task: asyncio.Task[Outcome]) -> None:
        nonlocal lost
        deadline = loop.time() + valid_for  # local estimate of the lease, on a monotonic clock
        while True:
            wait = min(settings.heartbeat_interval.total_seconds(), deadline - loop.time())
            await asyncio.wait([call_task], timeout=max(wait, 0))
            if call_task.done():
                return
            if loop.time() >= deadline:  # ownership uncertain: behave as if lost
                lost = True
                call_task.cancel()
                return
            sent_at = loop.time()
            try:
                renewed = await renew(conn, task, lease=settings.lease)
            except psycopg.Error:
                continue  # proves nothing: keep the old deadline
            if not renewed:  # someone else owns the task now
                lost = True
                call_task.cancel()
                return
            deadline = sent_at + valid_for

    async with asyncio.TaskGroup() as tg:
        call_task = tg.create_task(call(task))
        tg.create_task(heartbeat(call_task))

    if lost:
        return None
    outcome = call_task.result()
    if key is not None and isinstance(outcome, Succeeded):
        # Write-ahead: the paid response is stored before anything else can fail.
        outcome = Succeeded(await store(conn, key, outcome.response, task))
    decision = decide(outcome, attempts=task.attempts, policy=settings.retry, rng=rng)
    return await _record(conn, task, decision)


async def _record(
    conn: psycopg.AsyncConnection, task: ClaimedTask, decision: Decision
) -> Decision | None:
    return decision if await apply(conn, task, decision) else None


OnDone = Callable[[ClaimedTask, Decision | None], None]


async def worker_loop(
    conn: psycopg.AsyncConnection,
    call: Call,
    *,
    worker_id: str,
    settings: WorkerSettings,
    rng: random.Random,
    stop: asyncio.Event,
    on_done: OnDone | None = None,
) -> None:
    """Claim and run batches of tasks until `stop` is set; the current batch is always finished.

    `on_done` sees every task's recorded decision (None if the lease was lost).
    """
    while not stop.is_set():
        await fail_crash_loops(conn, max_lease_expiries=settings.max_lease_expiries)
        batch = await claim(
            conn,
            worker_id=worker_id,
            limit=settings.batch_size,
            lease=settings.lease,
            max_lease_expiries=settings.max_lease_expiries,
        )
        if not batch:
            with contextlib.suppress(TimeoutError):  # nothing to do: wait, but wake up on stop
                await asyncio.wait_for(stop.wait(), settings.idle_sleep.total_seconds())
            continue

        async def run_one(task: ClaimedTask) -> None:
            decision = await run_task(conn, task, call, settings=settings, rng=rng)
            if on_done is not None:
                on_done(task, decision)

        async with asyncio.TaskGroup() as tg:
            for task in batch:
                tg.create_task(run_one(task))
