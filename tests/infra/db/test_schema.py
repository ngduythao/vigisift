import asyncio
from collections.abc import Iterator

import psycopg
import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from tests.conftest import DATABASE_URL as TEST_URL
from vigisift.config import Settings
from vigisift.infra.db.database import apply_schema, create_engine

ADMIN_URL = "postgresql://postgres:postgres@127.0.0.1:5434/postgres"
FRESH = "vigisift_test_fresh"


@pytest.fixture
def fresh_database() -> Iterator[str]:
    """An empty database: the race only shows when the tables don't exist yet."""
    with psycopg.connect(ADMIN_URL, autocommit=True) as connection:
        connection.execute(f'DROP DATABASE IF EXISTS "{FRESH}"')
        connection.execute(f'CREATE DATABASE "{FRESH}"')
    yield f"postgresql+asyncpg://postgres:postgres@127.0.0.1:5434/{FRESH}"
    with psycopg.connect(ADMIN_URL, autocommit=True) as connection:
        connection.execute(f'DROP DATABASE IF EXISTS "{FRESH}" WITH (FORCE)')


async def test_instances_starting_together_on_an_empty_database(fresh_database: str) -> None:
    settings = Settings(_env_file=None, database_url=fresh_database)
    engines = [create_engine(settings) for _ in range(4)]
    try:
        await asyncio.gather(*(apply_schema(engine) for engine in engines))
    finally:
        for engine in engines:
            await engine.dispose()


async def test_an_unchanged_schema_takes_no_lock_on_busy_tables() -> None:
    """A no-op `ALTER TABLE` still waits for an exclusive lock, and every query queues behind it."""
    engine = create_engine(Settings(_env_file=None, database_url=TEST_URL))
    try:
        await apply_schema(engine)
        async with engine.connect() as busy:
            # A long transaction that has read the table, like a re-check or a report.
            await busy.execute(text("SELECT count(*) FROM camera_alerts"))

            await asyncio.wait_for(apply_schema(engine), timeout=3)
            await busy.rollback()
    finally:
        await engine.dispose()


async def test_a_changed_schema_gives_up_on_a_held_lock_instead_of_freezing() -> None:
    engine = create_engine(Settings(_env_file=None, database_url=TEST_URL))
    try:
        await apply_schema(engine)
        async with engine.begin() as connection:
            await connection.execute(text("UPDATE schema_state SET sha = 'older'"))
        async with engine.connect() as busy:
            await busy.execute(text("SELECT count(*) FROM camera_alerts"))

            with pytest.raises(DBAPIError, match="lock timeout"):
                await asyncio.wait_for(apply_schema(engine), timeout=15)
            await busy.rollback()
        await apply_schema(engine)
    finally:
        await engine.dispose()
