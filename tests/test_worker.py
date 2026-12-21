import asyncio
import random
from datetime import timedelta

import psycopg
import pytest
from psycopg.types.json import Jsonb

from verdict.cache_key import cache_key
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


async def attempts(db: psycopg.AsyncConnection) -> list[tuple]:
    cur = await db.execute(
        "select worker_id, claim_count, outcome, http_status, error, accepted"
        " from attempts order by id"
    )
    return await cur.fetchall()


async def test_a_success_is_completed(db: psycopg.AsyncConnection) -> None:
    task = await claim_one(db)

    assert await run(db, task, returning(Succeeded({}))) == Complete()
    assert await status(db) == "succeeded"


async def test_a_retryable_failure_is_rescheduled(db: psycopg.AsyncConnection) -> None:
    task = await claim_one(db)

    assert isinstance(await run(db, task, returning(Retryable("http 503"))), Retry)
    assert await status(db) == "pending"


async def test_a_permanent_failure_fails(db: psycopg.AsyncConnection) -> None:
    task = await claim_one(db)

    await run(db, task, returning(Permanent("http 400")))
    assert await status(db) == "failed"


@pytest.mark.parametrize(
    ("outcome", "recorded"),
    [
        (Succeeded({}), ("succeeded", 200, None)),
        (Retryable("http 503", http_status=503), ("retryable", 503, "http 503")),
        (Retryable("timeout"), ("retryable", None, "timeout")),
        (Permanent("http 400", http_status=400), ("permanent", 400, "http 400")),
    ],
)
async def test_every_call_is_recorded_as_an_attempt(
    db: psycopg.AsyncConnection, outcome: Outcome, recorded: tuple
) -> None:
    task = await claim_one(db)

    await run(db, task, returning(outcome))

    assert await attempts(db) == [("w1", 1, *recorded, True)]


async def test_an_attempt_records_the_latency_of_the_call(db: psycopg.AsyncConnection) -> None:
    task = await claim_one(db)

    await run(db, task, returning(Succeeded({}), delay=0.05))

    cur = await db.execute("select latency_ms from attempts")
    row = await cur.fetchone()
    assert row is not None and 50 <= row[0] < 1000


async def test_a_result_discarded_by_fencing_is_still_recorded(
    db: psycopg.AsyncConnection,
) -> None:
    # I4: the call happened (and may have been billed) even if its result cannot be accepted.
    task = await claim_one(db)
    await db.execute("update tasks set locked_until = now() - interval '1 second'")
    [_] = await claim(db, worker_id="w2", limit=1, lease=FAST.lease, max_lease_expiries=5)

    assert await run(db, task, returning(Succeeded({}))) is None
    assert await attempts(db) == [("w1", 1, "succeeded", 200, None, False)]
    cur = await db.execute("select status, locked_by, attempts from tasks")
    assert await cur.fetchone() == ("in_flight", "w2", 0)  # untouched by the zombie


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
        run(db, task, returning(Succeeded({}), delay=0.4)), try_to_steal()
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
        return Succeeded({})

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
    assert await attempts(db) == [("w1", 1, "cancelled", None, None, False)]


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
        decision = await run(db, task, returning(Succeeded({}), delay=10), settings=settings)

    assert decision is None
    assert await status(db) == "in_flight"  # left for the lease to expire
    assert await attempts(db) == [("w1", 1, "cancelled", None, None, False)]


BODY = {"model": "mock-a", "messages": [{"role": "user", "content": "q"}], "max_tokens": 8}


async def claim_with_body(db: psycopg.AsyncConnection, n: int = 1) -> list[ClaimedTask]:
    """`n` claimed samples of one item: one shared request body, one cache key per sample."""
    run_id = await create_run(db, name="t", seed=1, n_items=1, variants=["a"], samples_per_item=n)
    await db.execute(
        "insert into requests (run_id, item_index, variant, body) values (%s, 0, 'a', %s)",
        (run_id, Jsonb(BODY)),
    )
    return await claim(db, worker_id="w1", limit=n, lease=FAST.lease, max_lease_expiries=5)


def counting(outcome: Outcome) -> tuple[Call, list[ClaimedTask]]:
    calls: list[ClaimedTask] = []

    async def call(task: ClaimedTask) -> Outcome:
        calls.append(task)
        return outcome

    return call, calls


async def test_a_response_is_stored_before_the_task_completes(
    db: psycopg.AsyncConnection,
) -> None:
    [task] = await claim_with_body(db)

    assert await run(db, task, returning(Succeeded({"answer": 42}))) == Complete()
    cur = await db.execute("select key, status, response from cache")
    assert await cur.fetchall() == [(cache_key(BODY, sample_index=0), "completed", {"answer": 42})]


async def test_a_stored_response_completes_without_calling(db: psycopg.AsyncConnection) -> None:
    [task] = await claim_with_body(db)
    key = cache_key(BODY, sample_index=0)
    await db.execute(
        "insert into cache (key, status, owner_task_id, owner_claim_count, response)"
        " values (%s, 'completed', 999, 1, '{}')",
        (key,),
    )
    call, calls = counting(Succeeded({}))

    assert await run(db, task, call) == Complete()
    assert calls == []  # $0
    assert await status(db) == "succeeded"
    assert await attempts(db) == []  # no call, no attempt


async def test_a_key_with_a_live_owner_defers_without_an_attempt(
    db: psycopg.AsyncConnection,
) -> None:
    [task, other] = await claim_with_body(db, n=2)
    key = cache_key(BODY, sample_index=task.sample_index)
    await db.execute(
        "insert into cache (key, status, owner_task_id, owner_claim_count)"
        " values (%s, 'in_progress', %s, %s)",
        (key, other.id, other.claim_count),
    )
    call, calls = counting(Succeeded({}))

    decision = await run(db, task, call)

    assert isinstance(decision, Retry) and not decision.consume_attempt
    assert calls == []
    cur = await db.execute("select status, attempts from tasks where id = %s", (task.id,))
    assert await cur.fetchone() == ("pending", 0)
    assert await attempts(db) == []


async def test_an_infra_failure_is_never_stored(db: psycopg.AsyncConnection) -> None:
    [task] = await claim_with_body(db)

    await run(db, task, returning(Retryable("http 503")))

    cur = await db.execute("select status, response from cache")
    assert await cur.fetchall() == [("in_progress", None)]  # left for takeover (SPEC 4.3)
