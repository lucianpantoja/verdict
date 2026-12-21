import hashlib
import json
import math
from collections.abc import Callable
from datetime import timedelta
from decimal import Decimal
from pathlib import Path

import psycopg
import pytest

from verdict.experiment import ExperimentError, Params, load_experiment, start_run
from verdict.queue import claim

EXAMPLE = Path(__file__).parent.parent / "examples" / "arithmetic" / "experiment.yaml"
WriteExperiment = Callable[..., Path]  # the `write_experiment` fixture


def test_the_example_loads_and_renders_every_request() -> None:
    loaded = load_experiment(EXAMPLE)

    assert len(loaded.items) == 6
    assert len(loaded.requests) == 6 * 2
    dataset = EXAMPLE.parent / "dataset.jsonl"
    assert loaded.dataset_sha256 == hashlib.sha256(dataset.read_bytes()).hexdigest()
    assert loaded.requests[0, "cot"] == {
        "model": "mock-small",
        "messages": [
            {
                "role": "user",
                "content": "Think step by step, then write the final number alone on the last"
                " line.\n\nWhat is 17 + 25?",
            }
        ],
        "temperature": 0.7,
        "max_tokens": 256,
    }


def edit(path: Path, **changes: object) -> Path:
    """Apply `changes` to the experiment at `path` (None deletes a key)."""
    experiment = json.loads(path.read_text())
    for key, value in changes.items():
        if value is None:
            del experiment[key]
        else:
            experiment[key] = value
    path.write_text(json.dumps(experiment))
    return path


def variant(**changes: object) -> dict:
    return {"model": "mock-a", "params": {"max_tokens": 32}, "prompt": "prompt.j2", **changes}


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"sample_per_item": 2}, "Extra inputs are not permitted"),  # a typo is not ignored
        ({"variants": {"a": variant()}}, "at least 2 items"),
        ({"variants": {"a": variant(), "B c": variant()}}, "should match pattern"),
        ({"variants": {"a": variant(), "b": variant(params={})}}, "max_tokens"),
        (
            {
                "variants": {
                    "a": variant(),
                    "b": variant(params={"max_tokens": 9, "temperature": 3}),
                }
            },
            "less than or equal to 2",
        ),
        ({"seed": None}, "seed"),
        ({"budget": {"max_usd": 0}}, "greater than 0"),
        ({"budget": {"max_usd": "five"}}, "decimal"),
        ({"budget": {"max_dollars": 5}}, "Extra inputs are not permitted"),
        ({"dataset": "missing.jsonl"}, "missing.jsonl: No such file"),
    ],
)
def test_an_invalid_experiment_is_rejected(
    write_experiment: WriteExperiment, changes: dict, message: str
) -> None:
    path = edit(write_experiment(n_items=2), **changes)

    with pytest.raises(ExperimentError, match=message):
        load_experiment(path)


@pytest.mark.parametrize(
    ("dataset", "message"),
    [
        ('{"input": "q0"}\n{"input": \n', r"dataset.jsonl:2: invalid JSON"),
        ('{"input": "q0"}\n\n{"input": "q2"}\n', r"dataset.jsonl:2: blank line"),
        ('{"input": "q0", "answer": 1}\n', r"(?s)dataset.jsonl:1: .*Extra inputs"),
        ('{"expected": 1}\n', r"(?s)dataset.jsonl:1: .*input"),
        ("", "empty dataset"),
    ],
)
def test_an_invalid_dataset_is_rejected(
    write_experiment: WriteExperiment, dataset: str, message: str
) -> None:
    path = write_experiment(n_items=1)
    (path.parent / "dataset.jsonl").write_text(dataset)

    with pytest.raises(ExperimentError, match=message):
        load_experiment(path)


@pytest.mark.parametrize(
    ("template", "message"),
    [
        ("{{ inptu }}", "item 0, a: 'inptu' is undefined"),  # a typo fails at load time
        ("The answer is {{ expected }}", "'expected' is undefined"),  # never leaks the answer
        ("{% if %}", r"prompt.j2:1: "),
        ("{{ metadata.get('hint', '') }}", "renders empty"),
    ],
)
def test_an_invalid_template_is_rejected(
    write_experiment: WriteExperiment, template: str, message: str
) -> None:
    path = write_experiment(n_items=1)
    (path.parent / "prompt.j2").write_text(template)

    with pytest.raises(ExperimentError, match=message):
        load_experiment(path)


@pytest.mark.anyio
async def test_start_run_stores_the_run_its_tasks_and_their_requests(
    db: psycopg.AsyncConnection,
) -> None:
    loaded = load_experiment(EXAMPLE)

    run_id = await start_run(db, loaded)

    cur = await db.execute(
        "select experiment->>'name', dataset_sha256 from runs where id = %s", (run_id,)
    )
    assert await cur.fetchone() == ("arithmetic-cot-vs-direct", loaded.dataset_sha256)
    cur = await db.execute(
        "select (select count(*) from tasks), (select count(*) from requests)",
    )
    assert await cur.fetchone() == (6 * 2 * 2, 6 * 2)  # samples share their request

    tasks = await claim(
        db, worker_id="w1", limit=100, lease=timedelta(seconds=30), max_lease_expiries=5
    )
    assert len(tasks) == 24
    assert all(task.request == loaded.requests[task.item_index, task.variant] for task in tasks)


def test_a_negative_zero_temperature_is_stored_as_zero() -> None:
    # jsonb has no -0.0; normalizing here keeps the cache key equal before and after storing.
    temperature = Params(temperature=-0.0, max_tokens=1).temperature

    assert math.copysign(1, temperature) == 1


@pytest.mark.parametrize(
    ("file", "text"),
    [
        ("dataset.jsonl", '{"input": "a\\u0000b"}\n'),
        ("prompt.j2", "{{ input }}\u0000"),
    ],
)
def test_a_nul_character_is_rejected(
    write_experiment: WriteExperiment, file: str, text: str
) -> None:
    # Postgres text and jsonb reject NUL: fail at load time, not with a raw database error.
    path = write_experiment(n_items=1)
    (path.parent / file).write_text(text)

    with pytest.raises(ExperimentError, match="NUL character"):
        load_experiment(path)


@pytest.mark.anyio
async def test_start_run_stores_the_budget(
    db: psycopg.AsyncConnection, write_experiment: WriteExperiment
) -> None:
    loaded = load_experiment(write_experiment(n_items=1, budget={"max_usd": 5.10, "max_calls": 9}))

    run_id = await start_run(db, loaded)

    cur = await db.execute("select budget_usd, max_calls from runs where id = %s", (run_id,))
    assert await cur.fetchone() == (Decimal("5.1"), 9)  # exact: YAML's float goes through str


@pytest.mark.anyio
async def test_a_model_without_a_price_cannot_start(
    db: psycopg.AsyncConnection, write_experiment: WriteExperiment
) -> None:
    loaded = load_experiment(write_experiment(n_items=1, variants=("a", "z")))

    with pytest.raises(ExperimentError, match="no price for model.*mock-z"):
        await start_run(db, loaded)
    cur = await db.execute("select count(*) from runs")
    assert await cur.fetchone() == (0,)
