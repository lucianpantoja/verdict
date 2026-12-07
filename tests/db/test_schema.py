"""Smoke tests for the test database fixture: migrations applied, constraints active."""

import psycopg
import pytest

pytestmark = pytest.mark.anyio


async def insert_run(db: psycopg.AsyncConnection) -> object:
    cur = await db.execute("insert into runs (name, seed) values ('smoke', 1) returning id")
    row = await cur.fetchone()
    assert row is not None
    return row[0]


async def test_migrations_are_applied(db: psycopg.AsyncConnection) -> None:
    run_id = await insert_run(db)
    await db.execute(
        "insert into tasks (run_id, item_index, item_position, variant, sample_index)"
        " values (%s, 0, 5, 'a', 0)",
        (run_id,),
    )
    cur = await db.execute("select status, attempts, claim_count from tasks")
    assert await cur.fetchall() == [("pending", 0, 0)]


async def test_each_test_starts_empty(db: psycopg.AsyncConnection) -> None:
    cur = await db.execute("select count(*) from runs")
    assert await cur.fetchone() == (0,)


async def test_constraints_are_active(db: psycopg.AsyncConnection) -> None:
    run_id = await insert_run(db)
    with pytest.raises(psycopg.errors.CheckViolation, match="tasks_lease_iff_in_flight"):
        await db.execute(
            "insert into tasks (run_id, item_index, item_position, variant, sample_index, status)"
            " values (%s, 0, 0, 'a', 0, 'in_flight')",
            (run_id,),
        )
