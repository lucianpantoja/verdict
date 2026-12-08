"""Run creation: a run and all its tasks, written in one transaction."""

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

        # Next: draw item positions with random.Random(seed).shuffle and insert one task per
        # (item_index, variant, sample_index) with executemany.

    return run_id
