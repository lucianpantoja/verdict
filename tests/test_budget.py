import asyncio
import contextlib
import random
from collections.abc import Callable
from datetime import timedelta
from decimal import Decimal
from pathlib import Path

import httpx
import psycopg
import pytest
from hypothesis import given
from hypothesis import strategies as st
from psycopg.types.json import Jsonb

from verdict import budget
from verdict.budget import (
    Deferred,
    Exhausted,
    Lost,
    NoPrice,
    Price,
    Reserved,
    charge,
    prompt_token_bound,
)
from verdict.experiment import load_experiment, start_run
from verdict.ledger import Charge, spend_by_variant
from verdict.mock_provider.app import count_tokens, create_app
from verdict.provider import provider_call
from verdict.queue import Attempt, ClaimedTask, cancel_for_budget, claim, complete
from verdict.retry_policy import Cancel, Outcome, Permanent, Retry, Retryable, Succeeded
from verdict.runs import create_run
from verdict.worker import WorkerSettings, run_task, worker_loop

BODY = {"model": "mock-a", "messages": [{"role": "user", "content": "q"}], "max_tokens": 8}
MOCK_A = Price(Decimal(1), Decimal(2))  # conftest.PRICES
# (1 byte of content + 8 per message + 8 per request) prompt tokens at $1/M + 8 at $2/M
WORST = Decimal(17 + 8 * 2) / 1_000_000
FAST = WorkerSettings(heartbeat_interval=timedelta(milliseconds=20))


def test_costs_are_exact_decimals() -> None:
    price = Price(Decimal("0.15"), Decimal("0.60"))

    assert price.cost(1234, 100) == Decimal("0.0002451")  # a float would give 0.000245099999...


@given(st.lists(st.text(), min_size=1, max_size=4))
def test_the_prompt_bound_is_never_below_the_tokens_billed(contents: list[str]) -> None:
    request = {"messages": [{"role": "user", "content": c} for c in contents]}

    assert prompt_token_bound(request) >= sum(count_tokens(c) for c in contents)


HELD = Reserved(MOCK_A, WORST)
USAGE = {"usage": {"prompt_tokens": 10, "completion_tokens": 5}}


@pytest.mark.parametrize(
    ("outcome", "tokens", "cost"),
    [
        (Succeeded(USAGE), (10, 5), MOCK_A.cost(10, 5)),  # what the provider says it used
        (Succeeded({}), (None, None), WORST),  # a 200 without usage: assume the worst
        (Retryable("http 503", http_status=503), (None, None), Decimal(0)),  # errors: not billed
        (Retryable("http 429", consume_attempt=False, http_status=429), (None, None), Decimal(0)),
        (Permanent("http 400", http_status=400), (None, None), Decimal(0)),
        (Retryable("timeout"), (None, None), WORST),  # no response: it may have been billed
        (Retryable("invalid response body", http_status=200), (None, None), WORST),
        (None, (None, None), WORST),  # cancelled
    ],
)
def test_a_call_is_charged_what_verdict_can_know_it_cost(
    outcome: Outcome | None, tokens: tuple, cost: Decimal
) -> None:
    assert charge(outcome, HELD, model="mock-a") == Charge("mock-a", *tokens, cost_usd=cost)


async def tasks_with_budget(
    db: psycopg.AsyncConnection,
    n: int,
    *,
    budget_usd: Decimal | None = None,
    max_calls: int | None = None,
    claim_n: int | None = None,
) -> list[ClaimedTask]:
    """`n` tasks (samples of one item) of a run with this budget; claim `claim_n` of them."""
    run_id = await create_run(db, name="t", seed=1, n_items=1, variants=["a"], samples_per_item=n)
    await db.execute(
        "update runs set budget_usd = %s, max_calls = %s where id = %s",
        (budget_usd, max_calls, run_id),
    )
    await db.execute(
        "insert into requests (run_id, item_index, variant, body) values (%s, 0, 'a', %s)",
        (run_id, Jsonb(BODY)),
    )
    tasks = await claim(
        db, worker_id="w1", limit=claim_n or n, lease=FAST.lease, max_lease_expiries=5
    )
    return sorted(tasks, key=lambda t: t.id)  # RETURNING has no order


async def reserved_usd(db: psycopg.AsyncConnection) -> list[Decimal | None]:
    cur = await db.execute("select reserved_usd from tasks order by id")
    return [value for (value,) in await cur.fetchall()]


@pytest.mark.anyio
async def test_a_reservation_holds_the_worst_case(db: psycopg.AsyncConnection) -> None:
    [task] = await tasks_with_budget(db, 1, budget_usd=Decimal(1))

    assert await budget.reserve(db, task, BODY) == Reserved(MOCK_A, WORST)
    assert await reserved_usd(db) == [WORST]


@pytest.mark.anyio
async def test_a_run_without_limits_still_reserves(db: psycopg.AsyncConnection) -> None:
    [task] = await tasks_with_budget(db, 1)

    assert await budget.reserve(db, task, BODY) == Reserved(MOCK_A, WORST)


@pytest.mark.anyio
async def test_reservations_in_flight_defer_a_call_until_they_are_released(
    db: psycopg.AsyncConnection,
) -> None:
    first, second = await tasks_with_budget(db, 2, budget_usd=WORST * 3 / 2)
    assert isinstance(await budget.reserve(db, first, BODY), Reserved)

    assert await budget.reserve(db, second, BODY) == Deferred()

    cost = MOCK_A.cost(3, 2)
    attempt = Attempt("succeeded", timedelta(0), http_status=200)
    assert await complete(db, first, attempt, Charge("mock-a", 3, 2, cost))
    assert await reserved_usd(db) == [None, None]  # released by the transition
    cur = await db.execute("select spent_usd, calls from runs")
    assert await cur.fetchone() == (cost, 1)
    assert isinstance(await budget.reserve(db, second, BODY), Reserved)  # spent < the worst case


@pytest.mark.anyio
async def test_an_expired_lease_releases_its_reservation(db: psycopg.AsyncConnection) -> None:
    first, second = await tasks_with_budget(db, 2, budget_usd=WORST)
    assert isinstance(await budget.reserve(db, first, BODY), Reserved)
    assert await budget.reserve(db, second, BODY) == Deferred()

    await db.execute(
        "update tasks set locked_until = now() - interval '1 second' where id = %s", (first.id,)
    )

    assert isinstance(await budget.reserve(db, second, BODY), Reserved)


@pytest.mark.anyio
async def test_a_call_that_can_never_fit_exhausts_the_budget(db: psycopg.AsyncConnection) -> None:
    [task] = await tasks_with_budget(db, 1, budget_usd=WORST)
    await db.execute("update runs set spent_usd = %s", (Decimal("0.000001"),))

    assert await budget.reserve(db, task, BODY) == Exhausted()
    assert await reserved_usd(db) == [None]


@pytest.mark.anyio
async def test_max_calls_counts_calls_made_and_reserved(db: psycopg.AsyncConnection) -> None:
    first, second, third = await tasks_with_budget(db, 3, max_calls=2)
    await db.execute("update runs set calls = 1")
    assert isinstance(await budget.reserve(db, first, BODY), Reserved)

    assert await budget.reserve(db, second, BODY) == Deferred()  # 1 made + 1 reserved

    await db.execute("update runs set calls = 2")
    assert await budget.reserve(db, third, BODY) == Exhausted()


@pytest.mark.anyio
async def test_a_model_without_a_price_cannot_reserve(db: psycopg.AsyncConnection) -> None:
    [task] = await tasks_with_budget(db, 1)

    assert await budget.reserve(db, task, {**BODY, "model": "unknown"}) == NoPrice("unknown")


@pytest.mark.anyio
async def test_the_newest_price_applies(db: psycopg.AsyncConnection) -> None:
    [task] = await tasks_with_budget(db, 1)
    await db.execute(
        "insert into prices (model, effective_from, input_usd_per_mtok, output_usd_per_mtok)"
        " values ('mock-a', now() - interval '1 day', 100, 100),"
        "        ('mock-a', now() + interval '1 day', 100, 100)"  # not in force yet
    )

    assert await budget.reserve(db, task, BODY) == Reserved(MOCK_A, WORST)


@pytest.mark.anyio
async def test_a_task_this_worker_lost_reserves_nothing(db: psycopg.AsyncConnection) -> None:
    [task] = await tasks_with_budget(db, 1)
    await db.execute("update tasks set claim_count = claim_count + 1")

    assert await budget.reserve(db, task, BODY) == Lost()
    assert await reserved_usd(db) == [None]


@pytest.mark.anyio
async def test_concurrent_reservations_never_exceed_the_budget(
    db: psycopg.AsyncConnection, database_url: str
) -> None:
    # The race the function exists for: a reservation that waited for the run's lock must still
    # see every reservation committed while it waited.
    tasks = await tasks_with_budget(db, 20, budget_usd=WORST * 5)
    async with contextlib.AsyncExitStack() as stack:
        conns = [
            await stack.enter_async_context(
                await psycopg.AsyncConnection.connect(database_url, autocommit=True)
            )
            for _ in tasks
        ]  # connected first, so the reservations below really overlap

        results = await asyncio.gather(
            *(budget.reserve(conn, task, BODY) for conn, task in zip(conns, tasks, strict=True))
        )

    assert sum(isinstance(r, Reserved) for r in results) == 5
    assert sum(isinstance(r, Deferred) for r in results) == 15


@pytest.mark.anyio
async def test_a_new_claim_drops_the_reservation_of_the_expired_one(
    db: psycopg.AsyncConnection,
) -> None:
    [task] = await tasks_with_budget(db, 1)
    assert isinstance(await budget.reserve(db, task, BODY), Reserved)
    await db.execute("update tasks set locked_until = now() - interval '1 second'")

    [_] = await claim(db, worker_id="w2", limit=1, lease=FAST.lease, max_lease_expiries=5)

    assert await reserved_usd(db) == [None]  # the new owner reserves its own call


@pytest.mark.anyio
async def test_cancelling_for_budget_stops_the_run_but_not_calls_in_flight(
    db: psycopg.AsyncConnection,
) -> None:
    this, in_flight = await tasks_with_budget(db, 4, claim_n=2)  # two more stay pending

    assert await cancel_for_budget(db, this)

    cur = await db.execute("select status, failure_reason from tasks order by id")
    assert await cur.fetchall() == [
        ("cancelled", "budget exhausted"),
        ("in_flight", None),
        ("cancelled", "budget exhausted"),
        ("cancelled", "budget exhausted"),
    ]
    assert not await cancel_for_budget(db, this)  # fenced: no longer in flight


def returning(outcome: Outcome, delay: float = 0.0):
    async def call(task: ClaimedTask) -> Outcome:
        await asyncio.sleep(delay)
        return outcome

    return call


async def run(db: psycopg.AsyncConnection, task: ClaimedTask, call, settings=FAST):
    return await run_task(db, task, call, settings=settings, rng=random.Random(0))


async def spend(db: psycopg.AsyncConnection) -> tuple:
    cur = await db.execute(
        "select r.spent_usd, r.calls, (select sum(cost_usd) from ledger) from runs r"
    )
    row = await cur.fetchone()
    assert row is not None
    return row


@pytest.mark.anyio
async def test_the_worker_charges_what_the_call_used(db: psycopg.AsyncConnection) -> None:
    [task] = await tasks_with_budget(db, 1, budget_usd=Decimal(1))

    await run(db, task, returning(Succeeded(USAGE)))

    cost = MOCK_A.cost(10, 5)
    assert await spend(db) == (cost, 1, cost)
    assert await reserved_usd(db) == [None]


@pytest.mark.anyio
async def test_a_deferred_task_waits_without_calling_or_consuming_an_attempt(
    db: psycopg.AsyncConnection,
) -> None:
    first, second = await tasks_with_budget(db, 2, budget_usd=WORST)
    assert isinstance(await budget.reserve(db, first, BODY), Reserved)
    calls: list[ClaimedTask] = []

    async def call(task: ClaimedTask) -> Outcome:
        calls.append(task)
        return Succeeded(USAGE)

    decision = await run(db, second, call)

    assert isinstance(decision, Retry) and not decision.consume_attempt
    assert calls == []
    cur = await db.execute("select status, attempts from tasks where id = %s", (second.id,))
    assert await cur.fetchone() == ("pending", 0)


@pytest.mark.anyio
async def test_an_exhausted_budget_cancels_the_task_without_calling(
    db: psycopg.AsyncConnection,
) -> None:
    [task] = await tasks_with_budget(db, 1, budget_usd=WORST / 2)

    assert await run(db, task, returning(Succeeded(USAGE))) == Cancel("budget exhausted")
    assert await spend(db) == (Decimal(0), 0, None)


@pytest.mark.anyio
async def test_a_cancelled_call_is_charged_the_worst_case(db: psycopg.AsyncConnection) -> None:
    [task] = await tasks_with_budget(db, 1, budget_usd=Decimal(1))
    settings = WorkerSettings(
        lease=timedelta(milliseconds=300),
        deadline_margin=timedelta(milliseconds=100),
        heartbeat_interval=timedelta(seconds=10),  # never renews in time
    )

    async with asyncio.timeout(2):
        assert await run(db, task, returning(Succeeded(USAGE), delay=10), settings) is None

    assert await spend(db) == (WORST, 1, WORST)


@pytest.mark.anyio
async def test_p5_spend_never_exceeds_the_budget(
    db: psycopg.AsyncConnection,
    database_url: str,
    write_experiment: Callable[..., Path],
    prices: dict[str, Price],
) -> None:
    # DESIGN P5: a budget smaller than the experiment's cost. Workers run concurrently, so
    # reservations (not luck) must keep the spend under it.
    max_usd = Decimal("0.0008")  # about 10 of the 20 items (mock-a + mock-b)
    loaded = load_experiment(write_experiment(n_items=20, budget={"max_usd": str(max_usd)}))
    run_id = await start_run(db, loaded)
    app = create_app()
    transport = httpx.ASGITransport(app=app)
    stop = asyncio.Event()
    async with httpx.AsyncClient(transport=transport, base_url="http://mock") as client:
        call = provider_call(client, timeout=timedelta(seconds=1))

        async def worker(name: str) -> None:
            connect = psycopg.AsyncConnection.connect(database_url, autocommit=True)
            async with await connect as conn:
                settings = WorkerSettings(batch_size=4, busy_delay=timedelta(milliseconds=20))
                await worker_loop(
                    conn,
                    call,
                    worker_id=name,
                    settings=settings,
                    rng=random.Random(name),
                    stop=stop,
                )

        workers = [asyncio.create_task(worker(f"w{i}")) for i in range(3)]
        async with asyncio.timeout(20):
            while True:
                cur = await db.execute(
                    "select count(*) from tasks where status in ('pending', 'in_flight')"
                )
                if await cur.fetchone() == (0,):
                    break
                await asyncio.sleep(0.05)
        stop.set()
        await asyncio.gather(*workers)

    cur = await db.execute("select status, count(*) from tasks group by status")
    by_status = dict(await cur.fetchall())
    assert by_status["succeeded"] > 0 and by_status["cancelled"] > 0
    assert set(by_status) == {"succeeded", "cancelled"}

    # The mock's own billing is the oracle: what a provider would invoice.
    billed = sum(
        (
            prices[c.model].cost(c.prompt_tokens, c.completion_tokens)
            for c in app.state.billing.calls
        ),
        Decimal(0),
    )
    cur = await db.execute("select spent_usd from runs where id = %s", (run_id,))
    assert await cur.fetchone() == (billed,)  # Verdict charged exactly what was billed
    assert sum(v.cost_usd for v in await spend_by_variant(db, run_id)) == billed
    assert billed <= max_usd
