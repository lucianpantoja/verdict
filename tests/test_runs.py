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
