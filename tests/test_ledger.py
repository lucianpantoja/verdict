import asyncio
import random
from datetime import timedelta
from decimal import Decimal

import psycopg
import pytest
from psycopg.types.json import Jsonb

from verdict.budget import Price
from verdict.cache_key import cache_key
from verdict.ledger import VariantSpend, spend_by_variant
from verdict.queue import ClaimedTask, claim
from verdict.retry_policy import Outcome, Retryable, Succeeded
from verdict.runs import create_run
from verdict.worker import Call, WorkerSettings, run_task

pytestmark = pytest.mark.anyio

FAST = WorkerSettings(heartbeat_interval=timedelta(milliseconds=20))
MOCK_A = Price(Decimal(1), Decimal(2))  # conftest.PRICES
BODY = {"model": "mock-a", "messages": [{"role": "user", "content": "q"}], "max_tokens": 8}
WORST = Decimal(17 + 8 * 2) / 1_000_000  # see test_budget
USAGE = {"usage": {"prompt_tokens": 10, "completion_tokens": 5}}


async def claim_tasks(
    db: psycopg.AsyncConnection, *, variants: tuple[str, ...] = ("a",), samples: int = 1
) -> list[ClaimedTask]:
    run_id = await create_run(
        db, name="t", seed=1, n_items=1, variants=list(variants), samples_per_item=samples
    )
    for variant in variants:
        await db.execute(
            "insert into requests (run_id, item_index, variant, body) values (%s, 0, %s, %s)",
            (run_id, variant, Jsonb({**BODY, "model": f"mock-{variant}"})),
        )
    tasks = await claim(db, worker_id="w1", limit=100, lease=FAST.lease, max_lease_expiries=5)
    return sorted(tasks, key=lambda t: (t.variant, t.sample_index))  # RETURNING has no order


def returning(outcome: Outcome, delay: float = 0.0) -> Call:
    async def call(task: ClaimedTask) -> Outcome:
        await asyncio.sleep(delay)
        return outcome

    return call


async def run(db: psycopg.AsyncConnection, task: ClaimedTask, call: Call, settings=FAST):
    return await run_task(db, task, call, settings=settings, rng=random.Random(0))


async def ledger(db: psycopg.AsyncConnection) -> list[tuple]:
    cur = await db.execute(
        "select kind, model, prompt_tokens, completion_tokens, cost_usd, attempt_id is not null"
        " from ledger order by id"
    )
    return await cur.fetchall()


async def test_a_call_is_recorded_with_its_tokens_and_cost(db: psycopg.AsyncConnection) -> None:
    [task] = await claim_tasks(db)

    await run(db, task, returning(Succeeded(USAGE)))

    assert await ledger(db) == [("call", "mock-a", 10, 5, MOCK_A.cost(10, 5), True)]
    cur = await db.execute("select spent_usd, calls from runs")
    assert await cur.fetchone() == (MOCK_A.cost(10, 5), 1)


async def test_an_error_is_recorded_at_no_cost(db: psycopg.AsyncConnection) -> None:
    [task] = await claim_tasks(db)

    await run(db, task, returning(Retryable("http 503", http_status=503)))

    assert await ledger(db) == [("call", "mock-a", None, None, Decimal(0), True)]


async def test_a_call_whose_result_fencing_discards_is_still_recorded(
    db: psycopg.AsyncConnection,
) -> None:
    # The money was spent even though the result cannot be accepted.
    [task] = await claim_tasks(db)
    slow_heartbeat = WorkerSettings(heartbeat_interval=timedelta(seconds=10))  # never notices
    held = run(db, task, returning(Succeeded(USAGE), delay=0.1), slow_heartbeat)

    async def steal() -> None:
        await asyncio.sleep(0.05)  # after the reservation, during the call
        await db.execute("update tasks set claim_count = claim_count + 1")

    decision, _ = await asyncio.gather(held, steal())

    assert decision is None
    assert await ledger(db) == [("call", "mock-a", 10, 5, MOCK_A.cost(10, 5), True)]


async def test_a_cancelled_call_is_recorded_at_the_worst_case(
    db: psycopg.AsyncConnection,
) -> None:
    [task] = await claim_tasks(db)
    settings = WorkerSettings(
        lease=timedelta(milliseconds=300),
        deadline_margin=timedelta(milliseconds=100),
        heartbeat_interval=timedelta(seconds=10),  # never renews in time
    )

    async with asyncio.timeout(2):
        await run(db, task, returning(Succeeded(USAGE), delay=10), settings)

    assert await ledger(db) == [("call", "mock-a", None, None, WORST, True)]


async def test_a_cache_hit_is_recorded_free_with_the_tokens_it_saved(
    db: psycopg.AsyncConnection,
) -> None:
    [task] = await claim_tasks(db)
    await db.execute(
        "insert into cache (key, status, owner_task_id, owner_claim_count, response)"
        " values (%s, 'completed', 999, 1, %s)",
        (cache_key(BODY, sample_index=0), Jsonb(USAGE)),
    )

    await run(db, task, returning(Succeeded(USAGE)))

    assert await ledger(db) == [("cache_hit", "mock-a", 10, 5, Decimal(0), False)]
    cur = await db.execute("select spent_usd, calls from runs")
    assert await cur.fetchone() == (Decimal(0), 0)  # not a call


async def test_a_cache_hit_that_fencing_discards_is_not_recorded(
    db: psycopg.AsyncConnection,
) -> None:
    # The claim that completes the task records its own hit: one row per task, not per try.
    [task] = await claim_tasks(db)
    await db.execute(
        "insert into cache (key, status, owner_task_id, owner_claim_count, response)"
        " values (%s, 'completed', 999, 1, %s)",
        (cache_key(BODY, sample_index=0), Jsonb(USAGE)),
    )
    await db.execute("update tasks set claim_count = claim_count + 1")

    assert await run(db, task, returning(Succeeded(USAGE))) is None
    assert await ledger(db) == []


async def test_a_run_without_request_bodies_has_no_ledger(db: psycopg.AsyncConnection) -> None:
    await create_run(db, name="t", seed=1, n_items=1, variants=["a"], samples_per_item=1)
    [task] = await claim(db, worker_id="w1", limit=1, lease=FAST.lease, max_lease_expiries=5)

    await run(db, task, returning(Succeeded(USAGE)))

    assert await ledger(db) == []  # no model, no reservation: nothing to cost


async def test_the_ledger_is_append_only(db: psycopg.AsyncConnection) -> None:
    [task] = await claim_tasks(db)
    await run(db, task, returning(Succeeded(USAGE)))

    with pytest.raises(psycopg.errors.RaiseException, match="append-only: UPDATE"):
        await db.execute("update ledger set cost_usd = 0")
    with pytest.raises(psycopg.errors.RaiseException, match="append-only: DELETE"):
        await db.execute("delete from ledger")
    with pytest.raises(psycopg.errors.ForeignKeyViolation):
        await db.execute("delete from runs")  # money is never deleted with its run


async def test_a_cache_hit_cannot_cost_money(db: psycopg.AsyncConnection) -> None:
    [task] = await claim_tasks(db)

    with pytest.raises(psycopg.errors.CheckViolation, match="ledger_cache_hit_is_free"):
        await db.execute(
            "insert into ledger (run_id, task_id, kind, model, cost_usd)"
            " values (%s, %s, 'cache_hit', 'mock-a', 1)",
            (task.run_id, task.id),
        )


async def test_spend_by_variant_sums_the_ledger(db: psycopg.AsyncConnection) -> None:
    a1, a2, b1, b2 = await claim_tasks(db, variants=("a", "b"), samples=2)
    await run(db, a1, returning(Succeeded(USAGE)))
    await run(db, a2, returning(Retryable("http 503", http_status=503)))
    await run(db, b1, returning(Succeeded(USAGE)))
    await db.execute(
        "insert into cache (key, status, owner_task_id, owner_claim_count, response)"
        " values (%s, 'completed', %s, %s, %s)",
        (cache_key({**BODY, "model": "mock-b"}, sample_index=1), b1.id, 1, Jsonb(USAGE)),
    )
    await run(db, b2, returning(Succeeded(USAGE)))  # a hit

    mock_b = Price(Decimal(3), Decimal(15))
    assert await spend_by_variant(db, a1.run_id) == [
        VariantSpend(
            "a",
            calls=2,
            cache_hits=0,
            prompt_tokens=10,
            completion_tokens=5,
            cost_usd=MOCK_A.cost(10, 5),
        ),
        VariantSpend(
            "b",
            calls=1,
            cache_hits=1,
            prompt_tokens=10,
            completion_tokens=5,
            cost_usd=mock_b.cost(10, 5),
        ),
    ]
