"""Runs the migrations: on the connection VigiSift hands over at start (`migrate` in
infra/db/database.py), or on its own for the `alembic` command."""

import asyncio
import logging

from alembic import context
from sqlalchemy import Connection, text

from vigisift.config import Settings
from vigisift.infra.db.database import create_engine


def _run(connection: Connection) -> None:
    """Every missing migration in the caller's transaction (`engine.begin()`), which commits."""
    context.configure(connection=connection)
    # Instances starting together would race; one migrates at a time, and the others then find
    # the database current and change nothing.
    connection.execute(text("SELECT pg_advisory_xact_lock(hashtext('vigisift.schema'))"))
    # A migration waiting for a busy table's lock makes every query on that table queue behind
    # it: give up after 5 seconds (the start fails, saying so) rather than freeze.
    connection.execute(text("SET LOCAL lock_timeout = '5s'"))
    context.run_migrations()


async def _on_its_own() -> None:
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    engine = create_engine(Settings())
    try:
        async with engine.begin() as connection:
            await connection.run_sync(_run)
    finally:
        await engine.dispose()


handed_over = context.config.attributes.get("connection")
if handed_over is None:
    asyncio.run(_on_its_own())
else:
    _run(handed_over)
