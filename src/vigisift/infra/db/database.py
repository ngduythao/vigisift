import hashlib
import pathlib
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from sqlalchemy import text
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from vigisift.config import Settings

_SCHEMA = pathlib.Path(__file__).with_name("schema.sql")


def create_engine(settings: Settings) -> AsyncEngine:
    return create_async_engine(settings.database_url, pool_pre_ping=True)


def create_session_factory(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(engine, expire_on_commit=False)


def _statements(sql: str) -> list[str]:
    """Strip comments first, split statements after.

    The other way round, a ; inside a comment cuts a statement in two, and Postgres
    reports "syntax error at end of input" somewhere nobody expects.
    """
    code = "\n".join(
        line for line in sql.splitlines() if line.strip() and not line.strip().startswith("--")
    )
    return [chunk for chunk in code.split(";") if chunk.strip()]


def schema_sha() -> str:
    return hashlib.sha256(_SCHEMA.read_bytes()).hexdigest()


async def apply_schema(engine: AsyncEngine) -> None:
    """Bring the database to `schema.sql`, or do nothing if it's there already.

    Skipping matters: `ALTER TABLE ... ADD COLUMN IF NOT EXISTS` takes an exclusive lock on
    the table BEFORE it finds the column exists. Behind a long transaction it waits, and every
    query on the table queues behind it: one instance starting would freeze the others. So
    the schema runs only when the file changed, and then gives up on a lock after 5 seconds (the
    start fails with this in the log) rather than freezing. Stop instances of the previous
    version first: they don't keep the columns a new schema adds.
    """
    sha = schema_sha()
    async with engine.begin() as connection:
        # Instances starting together would race on `CREATE ... IF NOT EXISTS` and
        # `CREATE OR REPLACE VIEW`; one applies the schema at a time instead.
        await connection.execute(text("SELECT pg_advisory_xact_lock(hashtext('vigisift.schema'))"))
        await connection.execute(
            text(
                "CREATE TABLE IF NOT EXISTS schema_state ("
                " id BOOLEAN PRIMARY KEY DEFAULT TRUE CHECK (id),"
                " sha TEXT NOT NULL, applied_at TIMESTAMPTZ NOT NULL DEFAULT now())"
            )
        )
        applied = (await connection.execute(text("SELECT sha FROM schema_state"))).scalar()
        if applied == sha:
            return
        await connection.execute(text("SET LOCAL lock_timeout = '5s'"))
        for statement in _statements(_SCHEMA.read_text()):
            await connection.execute(text(statement))
        await connection.execute(
            text(
                "INSERT INTO schema_state (sha) VALUES (:sha)"
                " ON CONFLICT (id) DO UPDATE SET sha = EXCLUDED.sha, applied_at = now()"
            ),
            {"sha": sha},
        )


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
