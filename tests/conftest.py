import json
import os
from collections.abc import AsyncIterator, Callable, Iterator
from decimal import Decimal
from pathlib import Path

import psycopg
import pytest
from psycopg import sql
from psycopg.conninfo import make_conninfo

from verdict.budget import Price, set_price

MIGRATIONS_DIR = Path(__file__).parent.parent / "db" / "migrations"
# US$ per million tokens (input, output) for the models the tests use, set before each test.
PRICES = {"mock-small": ("0.15", "0.60"), "mock-a": ("1", "2"), "mock-b": ("3", "15")}
DEFAULT_DATABASE_URL = "postgresql://verdict:verdict@localhost:5432/verdict"
TEST_DATABASE = "verdict_test"


@pytest.fixture
def anyio_backend() -> str:
    """Run `@pytest.mark.anyio` tests on asyncio only."""
    return "asyncio"


def migrations_up() -> list[str]:
    """The `-- migrate:up` section of every migration, in order (what `dbmate up` runs)."""
    sections = []
    for path in sorted(MIGRATIONS_DIR.glob("*.sql")):
        text = path.read_text()
        up = text.split("-- migrate:up", 1)[1].split("-- migrate:down", 1)[0]
        sections.append(up)
    return sections


@pytest.fixture(scope="session")
def database_url() -> Iterator[str]:
    """A fresh `verdict_test` database with all migrations applied, dropped at the end.

    Created next to the database in `DATABASE_URL` (Compose locally, the service in CI), so tests
    never touch the development data.
    """
    admin_url = os.environ.get("DATABASE_URL", DEFAULT_DATABASE_URL)
    name = sql.Identifier(TEST_DATABASE)
    with psycopg.connect(admin_url, autocommit=True) as admin:
        admin.execute(sql.SQL("drop database if exists {} with (force)").format(name))
        admin.execute(sql.SQL("create database {}").format(name))

    url = make_conninfo(admin_url, dbname=TEST_DATABASE)
    with psycopg.connect(url, autocommit=True) as conn:
        for up in migrations_up():
            conn.execute(up)

    yield url

    with psycopg.connect(admin_url, autocommit=True) as admin:
        admin.execute(sql.SQL("drop database if exists {} with (force)").format(name))


@pytest.fixture
async def db(database_url: str) -> AsyncIterator[psycopg.AsyncConnection]:
    """An autocommit connection to an empty schema (tables truncated before each test)."""
    async with await psycopg.AsyncConnection.connect(database_url, autocommit=True) as conn:
        await conn.execute(
            "truncate runs, tasks, requests, cache, attempts, ledger, prices"
            " restart identity cascade"
        )
        for model, (input_price, output_price) in PRICES.items():
            await set_price(
                conn,
                model,
                input_usd_per_mtok=Decimal(input_price),
                output_usd_per_mtok=Decimal(output_price),
            )
        yield conn


@pytest.fixture
def prices() -> dict[str, Price]:
    """The prices `db` sets, by model."""
    return {model: Price(Decimal(i), Decimal(o)) for model, (i, o) in PRICES.items()}


@pytest.fixture
def write_experiment(tmp_path: Path) -> Callable[..., Path]:
    """Write an experiment with `n_items` items and one `mock-<variant>` variant per name."""

    def write(
        *,
        n_items: int,
        variants: tuple[str, ...] = ("a", "b"),
        samples: int = 1,
        budget: dict | None = None,
    ) -> Path:
        (tmp_path / "prompt.j2").write_text("Answer briefly.\n\n{{ input }}\n")
        lines = [json.dumps({"input": f"question {i}", "expected": i}) for i in range(n_items)]
        (tmp_path / "dataset.jsonl").write_text("\n".join(lines) + "\n")
        experiment = {
            "name": "test",
            "seed": 1,
            "dataset": "dataset.jsonl",
            "samples_per_item": samples,
            "variants": {
                name: {
                    "model": f"mock-{name}",
                    "params": {"max_tokens": 32},
                    "prompt": "prompt.j2",
                }
                for name in variants
            },
        }
        if budget is not None:
            experiment["budget"] = budget
        path = tmp_path / "experiment.yaml"
        path.write_text(json.dumps(experiment))  # JSON is valid YAML
        return path

    return write
