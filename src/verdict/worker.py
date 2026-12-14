"""The worker: run claimed tasks under a lease, then record what happened (SPEC §3, ADR 0002)."""

import asyncio
import random
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import timedelta

import psycopg

from verdict.queue import ClaimedTask, complete, fail, renew, retry
from verdict.retry_policy import Complete, Decision, Fail, Outcome, Retry, RetryPolicy, decide

Call = Callable[[ClaimedTask], Awaitable[Outcome]]


@dataclass(frozen=True)
class WorkerSettings:
    lease: timedelta = timedelta(seconds=30)
    heartbeat_interval: timedelta = timedelta(seconds=10)
    deadline_margin: timedelta = timedelta(seconds=2)
    max_lease_expiries: int = 5
    batch_size: int = 8
    idle_sleep: timedelta = timedelta(seconds=1)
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

    Returns the decision that was recorded, or None if the lease was lost (the call is cancelled and
    its result, if any, discarded).
    """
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
    decision = decide(call_task.result(), attempts=task.attempts, policy=settings.retry, rng=rng)
    return decision if await apply(conn, task, decision) else None
