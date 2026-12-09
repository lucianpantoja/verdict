"""Run creation: a run and all its tasks, written in one transaction."""

import random
from collections.abc import Sequence
from uuid import UUID

import psycopg


async def create_run(
    conn: psycopg.AsyncConnection,
    *,
    name: str,
    seed: int,
    n_items: int,
    variants: Sequence[str],
    samples_per_item: int,
) -> UUID:
    """Create a run and all its tasks in one transaction; return the run id."""
    if n_items < 1:
        raise ValueError("n_items must be >= 1")
    if samples_per_item < 1:
        raise ValueError("samples_per_item must be >= 1")
    if not variants:
        raise ValueError("variants must not be empty")

    async with conn.transaction():
        cur = await conn.execute(
            "insert into runs (name, seed) values (%s, %s) returning id",
            (name, seed),
        )
        row = await cur.fetchone()
        assert row is not None
        (run_id,) = row

        positions = list(range(n_items))
        random.Random(seed).shuffle(positions)

        rows = []
        for item_index in range(n_items):
            for variant in variants:
                for sample_index in range(samples_per_item):
                    rows.append((run_id, item_index, positions[item_index], variant, sample_index))

        cur = conn.cursor()
        await cur.executemany(
            "insert into tasks (run_id, item_index, item_position, variant, sample_index)"
            " values (%s, %s, %s, %s, %s)",
            rows,
        )

    return run_id
