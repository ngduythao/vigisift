import asyncio
import itertools
import os
import pathlib
import subprocess
import sys
from collections.abc import AsyncIterator, Callable, Iterator
from typing import cast

import psycopg
import pytest
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from alembic.util import CommandError
from sqlalchemy import Connection, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine

from tests.conftest import DATABASE_URL as TEST_URL
from vigisift.config import Settings
from vigisift.infra.db.database import (
    MIGRATIONS,
    alembic_config,
    create_engine,
    migrate,
)

ADMIN_URL = "postgresql://postgres:postgres@127.0.0.1:5434/postgres"
FRESH = "vigisift_test_fresh"
PYPROJECT = str(pathlib.Path(__file__).parents[3] / "pyproject.toml")


@pytest.fixture
def fresh_database() -> Iterator[str]:
    """An empty database: the race only shows when the tables don't exist yet."""
    with psycopg.connect(ADMIN_URL, autocommit=True) as connection:
        connection.execute(f'DROP DATABASE IF EXISTS "{FRESH}"')
        connection.execute(f'CREATE DATABASE "{FRESH}"')
    yield f"postgresql+asyncpg://postgres:postgres@127.0.0.1:5434/{FRESH}"
    with psycopg.connect(ADMIN_URL, autocommit=True) as connection:
        connection.execute(f'DROP DATABASE IF EXISTS "{FRESH}" WITH (FORCE)')


@pytest.fixture
async def fresh(fresh_database: str) -> AsyncIterator[AsyncEngine]:
    engine = create_engine(Settings(_env_file=None, database_url=fresh_database))
    yield engine
    await engine.dispose()


@pytest.fixture
async def test_engine() -> AsyncIterator[AsyncEngine]:
    engine = create_engine(Settings(_env_file=None, database_url=TEST_URL))
    yield engine
    await engine.dispose()


def _scripts() -> ScriptDirectory:
    config = Config()
    config.set_main_option("script_location", MIGRATIONS)
    return ScriptDirectory.from_config(config)


def _head() -> str | None:
    return _scripts().get_current_head()


async def _alembic(engine: AsyncEngine, run: Callable[[Connection], None]) -> None:
    async with engine.begin() as connection:
        await connection.run_sync(run)


async def _up(engine: AsyncEngine, revision: str) -> None:
    await _alembic(engine, lambda c: command.upgrade(alembic_config(c), revision))


async def _down(engine: AsyncEngine, revision: str) -> None:
    await _alembic(engine, lambda c: command.downgrade(alembic_config(c), revision))


async def _version(engine: AsyncEngine) -> str | None:
    async with engine.connect() as connection:
        return cast(
            str | None,
            (await connection.execute(text("SELECT version_num FROM alembic_version"))).scalar(),
        )


async def _schema(engine: AsyncEngine) -> list[tuple[object, ...]]:
    """Columns, constraints, indexes and views: what a migration and its undo must restore."""
    async with engine.connect() as connection:
        rows = await connection.execute(
            text(
                "SELECT 'column', table_name || '.' || column_name,"
                " concat_ws(' ', data_type, is_nullable, column_default, generation_expression)"
                " FROM information_schema.columns WHERE table_schema = 'public'"
                " UNION ALL SELECT 'constraint', conrelid::regclass || '.' || conname,"
                " pg_get_constraintdef(oid) FROM pg_constraint"
                " WHERE connamespace = 'public'::regnamespace"
                " UNION ALL SELECT 'index', indexname, indexdef FROM pg_indexes"
                " WHERE schemaname = 'public'"
                " UNION ALL SELECT 'view', viewname, definition FROM pg_views"
                " WHERE schemaname = 'public' ORDER BY 1, 2"
            )
        )
        return [tuple(row) for row in rows]


async def test_instances_starting_together_on_an_empty_database(
    fresh_database: str, fresh: AsyncEngine, tmp_path: pathlib.Path
) -> None:
    """Each a process of its own, as deployed: Alembic keeps its state per process."""
    env = {**os.environ, "DATABASE_URL": fresh_database}
    runs = [
        await asyncio.create_subprocess_exec(
            *(sys.executable, "-m", "alembic", "-c", PYPROJECT, "upgrade", "head"),
            cwd=tmp_path,  # away from the project's .env
            env=env,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
        for _ in range(4)
    ]
    outputs = await asyncio.wait_for(asyncio.gather(*(run.communicate() for run in runs)), 60)
    assert [run.returncode for run in runs] == [0, 0, 0, 0], outputs
    assert await _version(fresh) == _head()


async def test_a_database_from_before_migrations_is_brought_up_with_its_data(
    fresh: AsyncEngine,
) -> None:
    await _up(fresh, "0001")  # the old schema.sql, then made to look like before migrations:
    async with fresh.begin() as connection:
        await connection.execute(text("DROP TABLE alembic_version"))
        await connection.execute(text("CREATE TABLE schema_state (sha TEXT NOT NULL)"))
        await connection.execute(
            text(
                "INSERT INTO sites (id, name, ui_url, api_url) VALUES ('a', 'A', 'http://a', 'http://a')"
            )
        )

    await migrate(fresh)

    assert await _version(fresh) == _head()
    async with fresh.connect() as connection:
        assert (await connection.execute(text("SELECT id FROM sites"))).scalars().all() == ["a"]
        assert (
            await connection.execute(text("SELECT to_regclass('schema_state')"))
        ).scalar() is None


async def test_each_migration_undoes_exactly_what_it_did(fresh: AsyncEngine) -> None:
    """Up, down and up again, one at a time: a downgrade that leaves something behind, or
    removes too much, shows as a different schema."""
    revisions = [script.revision for script in reversed(list(_scripts().walk_revisions()))]
    await _up(fresh, revisions[0])  # the baseline can't be undone
    before = await _schema(fresh)
    for parent, revision in itertools.pairwise(revisions):
        await _up(fresh, revision)
        after = await _schema(fresh)
        await _down(fresh, parent)
        assert await _schema(fresh) == before, f"{revision} down"
        await _up(fresh, revision)
        assert await _schema(fresh) == after, f"{revision} up again"
        before = after


async def test_an_unchanged_schema_takes_no_lock_on_busy_tables(test_engine: AsyncEngine) -> None:
    """A no-op `ALTER TABLE` still waits for an exclusive lock, and every query queues behind it."""
    await migrate(test_engine)
    async with test_engine.connect() as busy:
        # A long transaction that has read the table, like a re-check or a report.
        await busy.execute(text("SELECT count(*) FROM camera_alerts"))

        await asyncio.wait_for(migrate(test_engine), timeout=3)
        await busy.rollback()


async def test_a_pending_migration_gives_up_on_a_held_lock_instead_of_freezing(
    test_engine: AsyncEngine,
) -> None:
    await migrate(test_engine)
    head = await _version(test_engine)
    async with test_engine.begin() as connection:
        # The baseline is due again, and its first `ALTER TABLE` needs camera_alerts alone.
        await connection.execute(text("DELETE FROM alembic_version"))
    try:
        async with test_engine.connect() as busy:
            await busy.execute(text("SELECT count(*) FROM camera_alerts"))

            with pytest.raises(DBAPIError, match="lock timeout"):
                await asyncio.wait_for(migrate(test_engine), timeout=15)
            await busy.rollback()
    finally:
        # Put the version back rather than migrate: later migrations needn't be idempotent.
        async with test_engine.begin() as connection:
            await connection.execute(
                text("INSERT INTO alembic_version VALUES (:v) ON CONFLICT DO NOTHING"), {"v": head}
            )


async def test_an_older_version_refuses_a_database_migrated_past_it(fresh: AsyncEngine) -> None:
    await migrate(fresh)
    async with fresh.begin() as connection:
        await connection.execute(text("UPDATE alembic_version SET version_num = 'from-the-future'"))

    with pytest.raises(CommandError, match="Can't locate revision") as refused:
        await migrate(fresh)
    assert "docs/04-deploy.md" in "".join(refused.value.__notes__)


def test_the_alembic_command_finds_the_same_migrations() -> None:
    """The way to inspect or undo migrations in a deployment (docs/04-deploy.md, "Upgrading")."""
    heads = subprocess.run(
        [sys.executable, "-m", "alembic", "-c", PYPROJECT, "heads"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    assert heads.split()[0] == _head()
