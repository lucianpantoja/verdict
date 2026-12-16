"""Chaos test (M1): workers crash and lose their leases at random while the provider misbehaves.

Asserts the queue's guarantees: no task is lost, and no task has more than one accepted result.
"""

import asyncio
import random
from collections import Counter
from collections.abc import Callable
from datetime import timedelta
from pathlib import Path

import httpx
import psycopg
import pytest

from verdict.experiment import load_experiment, start_run
from verdict.mock_provider.app import create_app
from verdict.mock_provider.faults import FaultConfig
from verdict.provider import provider_call
from verdict.queue import ClaimedTask
from verdict.retry_policy import Complete, Decision, Fail, RetryPolicy
from verdict.worker import WorkerSettings, worker_loop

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


async def test_workers_crashing_at_random_lose_nothing_and_never_double_accept(
    db: psycopg.AsyncConnection, database_url: str, write_experiment: Callable[..., Path]
) -> None:
    await start_run(db, load_experiment(write_experiment(n_items=40, variants=("a", "b"))))
    rng = random.Random(42)
    accepted: Counter[int] = Counter()  # task id -> accepted terminal results

    def on_done(task: ClaimedTask, decision: Decision | None) -> None:
        if isinstance(decision, Complete | Fail):
            accepted[task.id] += 1

    app = create_app(faults=FAULTS)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://mock") as client:
        call = provider_call(client, timeout=timedelta(milliseconds=300))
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

    cur = await db.execute("select status, count(*) from tasks group by status")
    by_status = dict(await cur.fetchall())
    assert set(by_status) <= {"succeeded", "failed"}  # 0 lost: every task is terminal
    assert sum(by_status.values()) == N_TASKS
    assert crashes > 0 and partitions > 0
    # Never two accepted results for one task. (Not "exactly one": a worker killed after the commit
    # but before reading the reply never learns that its write was accepted.)
    assert max(accepted.values()) == 1
