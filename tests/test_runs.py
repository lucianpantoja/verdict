import psycopg
import pytest

from verdict.runs import create_run

pytestmark = pytest.mark.anyio

VALID = {
    "name": "direct-vs-cot",
    "seed": 42,
    "n_items": 3,
    "variants": ["direct", "cot"],
    "samples_per_item": 2,
}


@pytest.mark.parametrize(
    ("override", "message"),
    [
        ({"n_items": 0}, "n_items"),
        ({"samples_per_item": 0}, "samples_per_item"),
        ({"variants": []}, "variants"),
    ],
)
async def test_invalid_arguments_are_rejected_before_touching_the_db(
    db: psycopg.AsyncConnection, override: dict[str, object], message: str
) -> None:
    with pytest.raises(ValueError, match=message):
        await create_run(db, **{**VALID, **override})
    cur = await db.execute("select count(*) from runs")
    assert await cur.fetchone() == (0,)


async def tasks_of(db: psycopg.AsyncConnection, run_id: object) -> list[tuple]:
    cur = await db.execute(
        "select item_index, item_position, variant, sample_index, status"
        " from tasks where run_id = %s order by item_index, variant, sample_index",
        (run_id,),
    )
    return await cur.fetchall()


async def test_creates_one_task_per_item_variant_and_sample(db: psycopg.AsyncConnection) -> None:
    run_id = await create_run(db, **VALID)
    tasks = await tasks_of(db, run_id)

    assert len(tasks) == 3 * 2 * 2
    combos = {(item, variant, sample) for item, _, variant, sample, _ in tasks}
    assert combos == {
        (item, variant, sample)
        for item in range(3)
        for variant in ["direct", "cot"]
        for sample in range(2)
    }
    assert {status for *_, status in tasks} == {"pending"}


async def test_tasks_of_the_same_item_share_one_position(db: psycopg.AsyncConnection) -> None:
    run_id = await create_run(db, **VALID)
    tasks = await tasks_of(db, run_id)

    positions_by_item: dict[int, set[int]] = {}
    for item, position, *_ in tasks:
        positions_by_item.setdefault(item, set()).add(position)

    assert all(len(positions) == 1 for positions in positions_by_item.values())
    assert {p for positions in positions_by_item.values() for p in positions} == {0, 1, 2}


async def test_same_seed_gives_the_same_order(db: psycopg.AsyncConnection) -> None:
    async def positions(seed: int) -> list[int]:
        run_id = await create_run(db, **{**VALID, "n_items": 20, "seed": seed})
        return [position for _, position, *_ in await tasks_of(db, run_id)]

    first = await positions(7)
    assert first == await positions(7)
    assert first != await positions(8)


async def test_failure_inserts_nothing(db: psycopg.AsyncConnection) -> None:
    with pytest.raises(psycopg.errors.UniqueViolation):
        await create_run(db, **{**VALID, "variants": ["a", "a"]})

    cur = await db.execute("select count(*) from runs")
    assert await cur.fetchone() == (0,)
