import asyncio
from datetime import timedelta

import psycopg
import pytest

from verdict.queue import claim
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
