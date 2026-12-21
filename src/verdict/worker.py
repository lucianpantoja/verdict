"""The worker: run claimed tasks under a lease, then record what happened (SPEC §3, ADR 0002)."""

import asyncio
import contextlib
import random
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import timedelta
from decimal import Decimal

import psycopg

from verdict import budget
from verdict.cache import Busy, Hit, Reserved, reserve, store
from verdict.cache_key import cache_key
from verdict.queue import (
    Attempt,
    ClaimedTask,
    cancel_for_budget,
    claim,
    complete,
    fail,
    fail_crash_loops,
    record_cancelled,
    renew,
    retry,
)
from verdict.retry_policy import (
    Cancel,
    Complete,
    Decision,
    Fail,
    Outcome,
    Permanent,
    Retry,
    Retryable,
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


async def apply(
    conn: psycopg.AsyncConnection,
    task: ClaimedTask,
    decision: Decision,
    attempt: Attempt | None = None,
) -> bool:
    """Write the decision as a fenced transition, with the attempt that led to it (if a call was
    made). False if this worker no longer owns the task; the attempt is recorded either way."""
    match decision:
        case Complete():
            return await complete(conn, task, attempt)
        case Retry(delay=delay, consume_attempt=consume_attempt):
            return await retry(conn, task, attempt, delay=delay, consume_attempt=consume_attempt)
        case Fail(reason=reason):
            return await fail(conn, task, attempt, reason=reason)
        case Cancel():
            return await cancel_for_budget(conn, task)


def attempt_of(outcome: Outcome, latency: timedelta, cost_usd: Decimal = Decimal(0)) -> Attempt:
    match outcome:
        case Succeeded():
            return Attempt("succeeded", latency, http_status=200, cost_usd=cost_usd)
        case Retryable(reason=reason, http_status=status):
            return Attempt("retryable", latency, status, error=reason, cost_usd=cost_usd)
        case Permanent(reason=reason, http_status=status):
            return Attempt("permanent", latency, status, error=reason, cost_usd=cost_usd)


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
    task reserves the key. Then the budget (SPEC §6): the call's worst case is reserved, or the task
    is deferred until calls in flight settle, or cancelled with its run's pending tasks (T10). Then
    it calls the provider, stores the response before completing, and charges what the call cost.

    Returns the decision that was recorded, or None if the lease was lost (the call is cancelled and
    its result, if any, discarded).
    """
    key = None
    held = None
    if (
        task.request is not None
    ):  # runs created without request bodies skip cache and budget (tests)
        key = cache_key(task.request, sample_index=task.sample_index)
        match await reserve(conn, key, task):
            case Hit():
                return await _record(conn, task, Complete())
            case Busy():
                jitter = 0.5 + rng.random()  # spread the retries of tasks waiting on one key
                return await _record(conn, task, Retry(settings.busy_delay * jitter, False))
            case Reserved():
                pass
        match await budget.reserve(conn, task, task.request):
            case budget.Reserved() as held:
                pass
            case budget.Deferred():
                jitter = 0.5 + rng.random()
                return await _record(conn, task, Retry(settings.busy_delay * jitter, False))
            case budget.Exhausted():
                return await _record(conn, task, Cancel("budget exhausted"))
            case budget.NoPrice(model=model):
                return await _record(conn, task, Fail(f"no price for model {model}"))
            case budget.Lost():
                return None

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

    started = loop.time()
    async with asyncio.TaskGroup() as tg:
        call_task = tg.create_task(call(task))
        tg.create_task(heartbeat(call_task))
    latency = timedelta(seconds=loop.time() - started)

    if lost:
        cost = budget.charge(None, held) if held is not None else Decimal(0)
        await record_cancelled(conn, task, latency=latency, cost_usd=cost)
        return None
    outcome = call_task.result()
    cost = budget.charge(outcome, held) if held is not None else Decimal(0)  # this call's response
    if key is not None and isinstance(outcome, Succeeded):
        # Write-ahead: the paid response is stored before anything else can fail.
        outcome = Succeeded(await store(conn, key, outcome.response, task))
    decision = decide(outcome, attempts=task.attempts, policy=settings.retry, rng=rng)
    return await _record(conn, task, decision, attempt_of(outcome, latency, cost))


async def _record(
    conn: psycopg.AsyncConnection,
    task: ClaimedTask,
    decision: Decision,
    attempt: Attempt | None = None,
) -> Decision | None:
    return decision if await apply(conn, task, decision, attempt) else None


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
