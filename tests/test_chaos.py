"""Chaos test (M1): workers crash and lose their leases at random while the provider misbehaves.

Asserts the queue's guarantees: no task is lost, and no task has more than one accepted result.
"""

import asyncio
import random
from collections import Counter
from collections.abc import Callable
from datetime import timedelta
from pathlib import Path
from uuid import UUID

import httpx
import psycopg
import pytest

from verdict.cache_key import cache_key
from verdict.experiment import load_experiment, start_run
from verdict.mock_provider.app import create_app
from verdict.mock_provider.faults import FaultConfig
from verdict.provider import provider_call
from verdict.queue import ClaimedTask
from verdict.retry_policy import Complete, Decision, Fail, RetryPolicy
from verdict.worker import Call, WorkerSettings, worker_loop

pytestmark = pytest.mark.anyio

N_TASKS = 80
N_WORKERS = 4
SETTINGS = WorkerSettings(
    lease=timedelta(seconds=1),
    heartbeat_interval=timedelta(milliseconds=200),
    deadline_margin=timedelta(milliseconds=200),
    batch_size=4,
    idle_sleep=timedelta(milliseconds=50),
    retry=RetryPolicy(
        max_attempts=8, base=timedelta(milliseconds=10), cap=timedelta(milliseconds=200)
    ),
)
FAULTS = FaultConfig(
    seed=7,
    latency_median_ms=30,
    latency_sigma=0.5,
    server_error_rate=0.1,
    rate_limit_rate=0.1,
    timeout_rate=0.05,
    hang_seconds=2,  # longer than the call timeout
    retry_after_seconds=0,
)


async def remaining(db: psycopg.AsyncConnection) -> int:
    cur = await db.execute("select count(*) from tasks where status in ('pending', 'in_flight')")
    row = await cur.fetchone()
    assert row is not None
    return row[0]


async def run_until_done(
    db: psycopg.AsyncConnection, database_url: str, call: Call, *, chaos: bool
) -> tuple[Counter[int], int, int]:
    """Run workers until no task is pending or in flight; with `chaos`, crash workers and expire
    leases at random. Returns accepted results per task id, crashes and partitions."""
    rng = random.Random(42)
    accepted: Counter[int] = Counter()  # task id -> accepted terminal results

    def on_done(task: ClaimedTask, decision: Decision | None) -> None:
        if isinstance(decision, Complete | Fail):
            accepted[task.id] += 1

    stop = asyncio.Event()

    async def worker(name: str) -> None:
        connect = psycopg.AsyncConnection.connect(database_url, autocommit=True)
        async with await connect as conn:
            await worker_loop(
                conn,
                call,
                worker_id=name,
                settings=SETTINGS,
                rng=random.Random(name),
                stop=stop,
                on_done=on_done,
            )

    workers = {f"w{i}": asyncio.create_task(worker(f"w{i}")) for i in range(N_WORKERS)}
    crashes = partitions = 0
    async with asyncio.timeout(60):
        while await remaining(db) > 0:
            await asyncio.sleep(0.25)
            if not chaos:
                continue
            if rng.random() < 0.5:
                # Crash: a worker dies mid-flight and writes nothing; its leases must expire.
                victim = rng.choice(sorted(workers))
                workers.pop(victim).cancel()
                crashes += 1
                name = f"w{N_WORKERS + crashes}"
                workers[name] = asyncio.create_task(worker(name))
            else:
                # Partition: every lease expires under live workers, which become zombies
                # racing the workers that reclaim their tasks. Only fencing keeps this safe.
                await db.execute(
                    "update tasks set locked_until = now() - interval '1 second'"
                    " where status = 'in_flight'"
                )
                partitions += 1
    stop.set()
    await asyncio.gather(*workers.values(), return_exceptions=True)
    return accepted, crashes, partitions


async def task_keys(db: psycopg.AsyncConnection, run_id: UUID, status: str) -> set[str]:
    """The cache keys of the run's tasks in `status`."""
    cur = await db.execute(
        "select r.body, t.sample_index from tasks t"
        " join requests r using (run_id, item_index, variant)"
        " where t.run_id = %s and t.status = %s",
        (run_id, status),
    )
    return {cache_key(body, sample_index=i) for body, i in await cur.fetchall()}


async def test_workers_crashing_at_random_lose_nothing_and_never_double_accept(
    db: psycopg.AsyncConnection, database_url: str, write_experiment: Callable[..., Path]
) -> None:
    loaded = load_experiment(write_experiment(n_items=40, variants=("a", "b")))
    first_run = await start_run(db, loaded)
    app = create_app(faults=FAULTS)
    billing = app.state.billing
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://mock") as client:
        call = provider_call(client, timeout=timedelta(milliseconds=300))

        accepted, crashes, partitions = await run_until_done(db, database_url, call, chaos=True)

        cur = await db.execute("select status, count(*) from tasks group by status")
        by_status = dict(await cur.fetchall())
        assert set(by_status) <= {"succeeded", "failed"}  # 0 lost: every task is terminal
        assert sum(by_status.values()) == N_TASKS
        assert crashes > 0 and partitions > 0
        # Never two accepted results for one task. (Not "exactly one": a worker killed after the
        # commit but before reading the reply never learns that its write was accepted.)
        assert max(accepted.values()) == 1

        # I4: every call is recorded. A succeeded task without an accepted attempt on its last claim
        # was completed from the cache, so another claim must own that response.
        cur = await db.execute(
            "select r.body, t.sample_index, t.id, t.claim_count, exists ("
            "  select from attempts a"
            "  where a.task_id = t.id and a.claim_count = t.claim_count and a.accepted)"
            " from tasks t join requests r using (run_id, item_index, variant)"
            " where t.status = 'succeeded'"
        )
        succeeded = await cur.fetchall()
        cur = await db.execute("select key, owner_task_id, owner_claim_count from cache")
        owners = {key: (task_id, claim_count) for key, task_id, claim_count in await cur.fetchall()}
        for body, sample_index, task_id, claim_count, has_attempt in succeeded:
            owner = owners[cache_key(body, sample_index=sample_index)]
            assert has_attempt or owner != (task_id, claim_count)
        # Zombies' calls are recorded too, as attempts whose result was discarded.
        cur = await db.execute("select count(*) from attempts where not accepted")
        assert await cur.fetchone() > (0,)

        # The ledger is the only record of money: the run's spend is derived from it, and every
        # call (attempt) has exactly one ledger row.
        cur = await db.execute(
            "select r.spent_usd, r.calls,"
            "       (select sum(cost_usd) from ledger l where l.run_id = r.id),"
            "       (select count(*) from ledger l where l.run_id = r.id and l.kind = 'call'),"
            "       (select count(*) from attempts a join tasks t on t.id = a.task_id"
            "        where t.run_id = r.id)"
            " from runs r"
        )
        [(spent, calls, ledger_cost, ledger_calls, n_attempts)] = await cur.fetchall()
        assert (spent, calls) == (ledger_cost, ledger_calls)
        assert ledger_calls == n_attempts
        assert spent > 0

        # Write-ahead: every succeeded task's response is in the cache.
        cur = await db.execute("select key from cache where status = 'completed'")
        recorded = {key for (key,) in await cur.fetchall()}
        assert await task_keys(db, first_run, "succeeded") <= recorded

        # Rerun the same experiment: a recorded response is never bought again (ADR 0003).
        billed_before = len(billing.calls)
        second_run = await start_run(db, loaded)
        await run_until_done(db, database_url, call, chaos=False)

        bought_again = {c.idempotency_key for c in billing.calls[billed_before:]}
        assert not bought_again & recorded
        assert await task_keys(db, second_run, "succeeded") == recorded | bought_again
