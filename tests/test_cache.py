import asyncio
from datetime import timedelta

import psycopg
import pytest

from verdict.cache import Busy, Hit, Reserved, reserve, store
from verdict.queue import ClaimedTask, claim, retry
from verdict.runs import create_run

pytestmark = pytest.mark.anyio

KEY = "a" * 64
LEASE = timedelta(seconds=30)


async def claim_two(db: psycopg.AsyncConnection) -> tuple[ClaimedTask, ClaimedTask]:
    """Two in-flight tasks; in these tests they share one cache key."""
    await create_run(db, name="t", seed=1, n_items=1, variants=["a", "b"], samples_per_item=1)
    first, second = await claim(db, worker_id="w1", limit=2, lease=LEASE, max_lease_expiries=5)
    return first, second


async def owner(db: psycopg.AsyncConnection) -> tuple[int, int]:
    cur = await db.execute("select owner_task_id, owner_claim_count from cache")
    row = await cur.fetchone()
    assert row is not None
    return row


async def test_the_first_task_reserves_a_new_key(db: psycopg.AsyncConnection) -> None:
    first, _ = await claim_two(db)

    assert await reserve(db, KEY, first) == Reserved()
    assert await owner(db) == (first.id, first.claim_count)


async def test_a_live_owner_makes_others_wait(db: psycopg.AsyncConnection) -> None:
    first, second = await claim_two(db)
    await reserve(db, KEY, first)

    assert await reserve(db, KEY, second) == Busy()
    assert await owner(db) == (first.id, first.claim_count)


async def test_a_completed_key_is_a_hit(db: psycopg.AsyncConnection) -> None:
    first, second = await claim_two(db)
    await reserve(db, KEY, first)
    await db.execute(
        "update cache set status = 'completed', response = '{\"ok\": true}' where key = %s", (KEY,)
    )

    assert await reserve(db, KEY, second) == Hit({"ok": True})


async def test_a_crashed_owner_is_taken_over(db: psycopg.AsyncConnection) -> None:
    first, second = await claim_two(db)
    await reserve(db, KEY, first)
    await db.execute(
        "update tasks set locked_until = now() - interval '1 second' where id = %s", (first.id,)
    )

    assert await reserve(db, KEY, second) == Reserved()
    assert await owner(db) == (second.id, second.claim_count)


async def test_an_owner_that_retried_is_taken_over_even_by_itself(
    db: psycopg.AsyncConnection,
) -> None:
    # Decision (b), SPEC 4.3: after an infra failure the reservation is left in place; the owner
    # is no longer in flight with that claim_count, so whoever comes next takes over.
    first, _ = await claim_two(db)
    await reserve(db, KEY, first)
    await retry(db, first, delay=timedelta(0), consume_attempt=True)
    [again] = await claim(db, worker_id="w2", limit=1, lease=LEASE, max_lease_expiries=5)
    assert again.id == first.id and again.claim_count == first.claim_count + 1

    assert await reserve(db, KEY, again) == Reserved()
    assert await owner(db) == (again.id, again.claim_count)


async def test_a_deleted_owner_is_taken_over(db: psycopg.AsyncConnection) -> None:
    first, second = await claim_two(db)
    await db.execute(
        "insert into cache (key, status, owner_task_id, owner_claim_count)"
        " values (%s, 'in_progress', 999999, 1)",
        (KEY,),
    )

    assert await reserve(db, KEY, first) == Reserved()


async def test_concurrent_tasks_never_both_reserve(
    db: psycopg.AsyncConnection, database_url: str
) -> None:
    await create_run(db, name="t", seed=1, n_items=10, variants=["a"], samples_per_item=1)
    tasks = await claim(db, worker_id="w1", limit=10, lease=LEASE, max_lease_expiries=5)

    async def try_reserve(task: ClaimedTask):
        async with await psycopg.AsyncConnection.connect(database_url, autocommit=True) as conn:
            return await reserve(conn, KEY, task)

    results = await asyncio.gather(*(try_reserve(t) for t in tasks))

    assert results.count(Reserved()) == 1
    assert results.count(Busy()) == 9


async def test_concurrent_takeovers_of_a_dead_owner_have_one_winner(
    db: psycopg.AsyncConnection, database_url: str
) -> None:
    await create_run(db, name="t", seed=1, n_items=10, variants=["a"], samples_per_item=1)
    dead, *others = await claim(db, worker_id="w1", limit=10, lease=LEASE, max_lease_expiries=5)
    await reserve(db, KEY, dead)
    await db.execute(
        "update tasks set locked_until = now() - interval '1 second' where id = %s", (dead.id,)
    )

    async def try_reserve(task: ClaimedTask):
        async with await psycopg.AsyncConnection.connect(database_url, autocommit=True) as conn:
            return await reserve(conn, KEY, task)

    results = await asyncio.gather(*(try_reserve(t) for t in others))

    assert results.count(Reserved()) == 1
    assert results.count(Busy()) == 8


async def test_store_completes_the_key(db: psycopg.AsyncConnection) -> None:
    first, second = await claim_two(db)
    await reserve(db, KEY, first)

    assert await store(db, KEY, {"answer": 1}, first) == {"answer": 1}
    assert await reserve(db, KEY, second) == Hit({"answer": 1})


async def test_the_first_stored_response_wins(db: psycopg.AsyncConnection) -> None:
    # A's lease expires mid-call, B takes over; both get paid responses. Whichever arrives first
    # is stored, and the other task uses it: one response per key, forever.
    first, second = await claim_two(db)
    await reserve(db, KEY, first)
    await db.execute(
        "update tasks set locked_until = now() - interval '1 second' where id = %s", (first.id,)
    )
    await reserve(db, KEY, second)

    assert await store(db, KEY, {"answer": "A"}, first) == {"answer": "A"}
    assert await store(db, KEY, {"answer": "B"}, second) == {"answer": "A"}
    assert await owner(db) == (first.id, first.claim_count)  # provenance: who produced it
