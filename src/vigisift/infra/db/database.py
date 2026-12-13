from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from alembic import command
from alembic.config import Config
from alembic.util import CommandError
from sqlalchemy import Connection
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from vigisift.config import Settings

# Also in pyproject.toml, `[tool.alembic]`, for the `alembic` command.
MIGRATIONS = "vigisift.infra.db:migrations"


def create_engine(settings: Settings) -> AsyncEngine:
    return create_async_engine(settings.database_url, pool_pre_ping=True)


def create_session_factory(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(engine, expire_on_commit=False)


def sql_statements(sql: str) -> list[str]:
    """Strip comments first, split statements after.

    The other way round, a ; inside a comment cuts a statement in two, and Postgres
    reports "syntax error at end of input" somewhere nobody expects.
    """
    code = "\n".join(
        line for line in sql.splitlines() if line.strip() and not line.strip().startswith("--")
    )
    return [chunk for chunk in code.split(";") if chunk.strip()]


def alembic_config(connection: Connection) -> Config:
    """Alembic's settings, for running migrations on this connection (migrations/env.py)."""
    config = Config()
    config.set_main_option("script_location", MIGRATIONS)
    config.attributes["connection"] = connection
    return config


def _upgrade(connection: Connection) -> None:
    try:
        command.upgrade(alembic_config(connection), "head")
    except CommandError as error:
        # Mostly "Can't locate revision": a newer version migrated this database.
        error.add_note('An older VigiSift on a newer database? docs/04-deploy.md, "Upgrading".')
        raise


async def migrate(engine: AsyncEngine) -> None:
    """Run the migrations the database lacks (infra/db/migrations), in one transaction.

    With none missing, nothing is locked: even a no-op `ALTER TABLE ... ADD COLUMN IF NOT
    EXISTS` takes an exclusive lock on the table, and behind a long transaction every query on
    the table would queue behind it. A migration gives up on a lock after 5 seconds (env.py).
    Stop instances of the previous version first: they don't know the columns a migration adds.
    One call at a time in a process: Alembic keeps its state in module globals.
    """
    async with engine.begin() as connection:
        await connection.run_sync(_upgrade)


@asynccontextmanager
async def session_scope(
    factory: async_sessionmaker[AsyncSession],
) -> AsyncIterator[AsyncSession]:
    session = factory()
    try:
        yield session
        await session.commit()
    except BaseException:
        await session.rollback()
        raise
    finally:
        await session.close()
