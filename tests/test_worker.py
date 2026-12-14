import asyncio
import random
from datetime import timedelta

import psycopg
import pytest

from verdict.queue import ClaimedTask, claim
from verdict.retry_policy import Complete, Outcome, Permanent, Retry, Retryable, Succeeded
from verdict.runs import create_run
from verdict.worker import Call, WorkerSettings, run_task

pytestmark = pytest.mark.anyio

ONE_TASK = {"name": "t", "seed": 1, "n_items": 1, "variants": ["a"], "samples_per_item": 1}
FAST = WorkerSettings(heartbeat_interval=timedelta(milliseconds=20))


async def claim_one(db: psycopg.AsyncConnection) -> ClaimedTask:
    await create_run(db, **ONE_TASK)
    [task] = await claim(db, worker_id="w1", limit=1, lease=FAST.lease, max_lease_expiries=5)
    return task


async def status(db: psycopg.AsyncConnection) -> str:
    cur = await db.execute("select status from tasks")
    row = await cur.fetchone()
    assert row is not None
    return row[0]


def returning(outcome: Outcome, delay: float = 0.0) -> Call:
    """A fake provider call that answers `outcome` after `delay` seconds."""

    async def call(task: ClaimedTask) -> Outcome:
        await asyncio.sleep(delay)
        return outcome

    return call


async def run(db: psycopg.AsyncConnection, task: ClaimedTask, call: Call, settings=FAST):
    return await run_task(db, task, call, settings=settings, rng=random.Random(0))


async def test_a_success_is_completed(db: psycopg.AsyncConnection) -> None:
    task = await claim_one(db)

    assert await run(db, task, returning(Succeeded())) == Complete()
    assert await status(db) == "succeeded"


async def test_a_retryable_failure_is_rescheduled(db: psycopg.AsyncConnection) -> None:
    task = await claim_one(db)

    assert isinstance(await run(db, task, returning(Retryable("http 503"))), Retry)
    assert await status(db) == "pending"


async def test_a_permanent_failure_fails(db: psycopg.AsyncConnection) -> None:
    task = await claim_one(db)

    await run(db, task, returning(Permanent("http 400")))
    assert await status(db) == "failed"


async def test_the_heartbeat_keeps_the_lease_during_a_long_call(
    db: psycopg.AsyncConnection, database_url: str
) -> None:
    task = await claim_one(db)
    await db.execute("update tasks set locked_until = now() + interval '50 milliseconds'")

    async def try_to_steal() -> list[ClaimedTask]:
        await asyncio.sleep(0.2)  # the original 50 ms lease is long gone by now
        async with await psycopg.AsyncConnection.connect(database_url, autocommit=True) as other:
            return await claim(
                other, worker_id="w2", limit=1, lease=FAST.lease, max_lease_expiries=5
            )

    decision, stolen = await asyncio.gather(
        run(db, task, returning(Succeeded(), delay=0.4)), try_to_steal()
    )
    assert stolen == []
    assert decision == Complete()


async def test_losing_the_lease_cancels_the_call(
    db: psycopg.AsyncConnection, database_url: str
) -> None:
    task = await claim_one(db)
    cancelled = asyncio.Event()

    async def slow_call(task: ClaimedTask) -> Outcome:
        try:
            await asyncio.sleep(10)
        except asyncio.CancelledError:
            cancelled.set()
            raise
        return Succeeded()

    async def steal() -> None:
        await asyncio.sleep(0.05)
        connect = psycopg.AsyncConnection.connect(database_url, autocommit=True)
        async with await connect as other, other.transaction():  # expire and reclaim atomically
            await other.execute("update tasks set locked_until = now() - interval '1 second'")
            await claim(other, worker_id="w2", limit=1, lease=FAST.lease, max_lease_expiries=5)

    async with asyncio.timeout(2):
        decision, _ = await asyncio.gather(run(db, task, slow_call), steal())

    assert decision is None
    assert cancelled.is_set()
    cur = await db.execute("select locked_by from tasks")
    assert await cur.fetchone() == ("w2",)


async def test_the_local_deadline_cancels_a_call_that_outlives_its_lease(
    db: psycopg.AsyncConnection,
) -> None:
    task = await claim_one(db)
    settings = WorkerSettings(
        lease=timedelta(milliseconds=300),
        deadline_margin=timedelta(milliseconds=100),
        heartbeat_interval=timedelta(seconds=10),  # never renews in time
    )

    async with asyncio.timeout(2):
        decision = await run(db, task, returning(Succeeded(), delay=10), settings=settings)

    assert decision is None
    assert await status(db) == "in_flight"  # left for the lease to expire
