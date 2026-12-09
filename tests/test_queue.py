import asyncio
from datetime import timedelta

import psycopg
import pytest

from verdict.queue import ClaimedTask, claim, complete, fail, retry
from verdict.runs import create_run

pytestmark = pytest.mark.anyio

LEASE = timedelta(seconds=30)
RUN = {"name": "test", "seed": 1, "n_items": 4, "variants": ["a", "b"], "samples_per_item": 1}


async def test_claim_takes_tasks_in_claim_order(db: psycopg.AsyncConnection) -> None:
    await create_run(db, **RUN)

    claimed = await claim(db, worker_id="w1", limit=2, lease=LEASE, max_claims=5)

    assert len(claimed) == 2
    assert all(task.claim_count == 1 for task in claimed)
    cur = await db.execute(
        "select item_position, status, locked_by from tasks"
        " where id = any(%s) order by item_position",
        ([task.id for task in claimed],),
    )
    assert await cur.fetchall() == [(0, "in_flight", "w1"), (0, "in_flight", "w1")]


async def test_a_task_with_a_live_lease_is_not_claimed_again(db: psycopg.AsyncConnection) -> None:
    await create_run(db, **RUN)

    first = await claim(db, worker_id="w1", limit=100, lease=LEASE, max_claims=5)
    second = await claim(db, worker_id="w2", limit=100, lease=LEASE, max_claims=5)

    assert len(first) == 8
    assert second == []


async def test_an_expired_lease_is_claimed_again_with_a_new_token(
    db: psycopg.AsyncConnection,
) -> None:
    await create_run(db, **{**RUN, "n_items": 1, "variants": ["a"]})
    [first] = await claim(db, worker_id="w1", limit=1, lease=LEASE, max_claims=5)

    await db.execute("update tasks set locked_until = now() - interval '1 second'")
    [second] = await claim(db, worker_id="w2", limit=1, lease=LEASE, max_claims=5)

    assert second.id == first.id
    assert (first.claim_count, second.claim_count) == (1, 2)


async def test_a_task_at_max_claims_is_not_claimed(db: psycopg.AsyncConnection) -> None:
    await create_run(db, **{**RUN, "n_items": 1, "variants": ["a"]})
    await db.execute("update tasks set claim_count = 5")

    assert await claim(db, worker_id="w1", limit=1, lease=LEASE, max_claims=5) == []


async def test_concurrent_workers_never_claim_the_same_task(
    db: psycopg.AsyncConnection, database_url: str
) -> None:
    await create_run(db, **{**RUN, "n_items": 50})  # 100 tasks

    async def worker(name: str) -> list[int]:
        async with await psycopg.AsyncConnection.connect(database_url, autocommit=True) as conn:
            ids = []
            while batch := await claim(conn, worker_id=name, limit=3, lease=LEASE, max_claims=5):
                ids += [task.id for task in batch]
            return ids

    results = await asyncio.gather(*(worker(f"w{i}") for i in range(5)))

    all_ids = [task_id for ids in results for task_id in ids]
    assert len(all_ids) == 100
    assert len(set(all_ids)) == 100


ONE_TASK = {**RUN, "n_items": 1, "variants": ["a"]}


async def claim_one(db: psycopg.AsyncConnection) -> ClaimedTask:
    await create_run(db, **ONE_TASK)
    [task] = await claim(db, worker_id="w1", limit=1, lease=LEASE, max_claims=5)
    return task


async def task_row(db: psycopg.AsyncConnection) -> tuple:
    cur = await db.execute(
        "select status, attempts, locked_by, failure_reason, due_at > now() from tasks"
    )
    row = await cur.fetchone()
    assert row is not None
    return row


async def test_complete_marks_succeeded_and_clears_the_lease(db: psycopg.AsyncConnection) -> None:
    task = await claim_one(db)

    assert await complete(db, task)
    assert await task_row(db) == ("succeeded", 1, None, None, False)
    assert not await complete(db, task)  # no longer in flight


async def test_a_stale_owner_cannot_write(db: psycopg.AsyncConnection) -> None:
    stale = await claim_one(db)
    await db.execute("update tasks set locked_until = now() - interval '1 second'")
    [owner] = await claim(db, worker_id="w2", limit=1, lease=LEASE, max_claims=5)

    assert not await complete(db, stale)
    assert not await retry(db, stale, delay=timedelta(0), consume_attempt=True)
    assert not await fail(db, stale, reason="late")
    assert await complete(db, owner)


async def test_retry_waits_for_the_delay(db: psycopg.AsyncConnection) -> None:
    task = await claim_one(db)

    assert await retry(db, task, delay=timedelta(seconds=60), consume_attempt=True)
    assert await task_row(db) == ("pending", 1, None, None, True)
    assert await claim(db, worker_id="w1", limit=1, lease=LEASE, max_claims=5) == []


async def test_a_rate_limit_retry_does_not_consume_an_attempt(
    db: psycopg.AsyncConnection,
) -> None:
    task = await claim_one(db)

    assert await retry(db, task, delay=timedelta(0), consume_attempt=False)
    assert (await task_row(db))[1] == 0
    [again] = await claim(db, worker_id="w1", limit=1, lease=LEASE, max_claims=5)
    assert again.claim_count == 2


async def test_fail_records_the_reason(db: psycopg.AsyncConnection) -> None:
    task = await claim_one(db)

    assert await fail(db, task, reason="permanent: 400")
    assert await task_row(db) == ("failed", 1, None, "permanent: 400", False)
