import os
from collections.abc import AsyncIterator, Iterator
from pathlib import Path

import psycopg
import pytest
from psycopg import sql
from psycopg.conninfo import make_conninfo

MIGRATIONS_DIR = Path(__file__).parent.parent / "db" / "migrations"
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
        await conn.execute("truncate runs, tasks restart identity cascade")
        yield conn
