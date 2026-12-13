"""Baseline: the schema before migrations (v0001_baseline.sql).

Revision ID: 0001
Revises:
"""

import pathlib

from alembic import op

from vigisift.infra.db.database import sql_statements

revision = "0001"
down_revision: str | None = None
branch_labels: str | None = None
depends_on: str | None = None


def upgrade() -> None:
    for statement in sql_statements(pathlib.Path(__file__).with_suffix(".sql").read_text()):
        op.execute(statement)


def downgrade() -> None:
    raise NotImplementedError("the baseline can't be undone: restore a backup instead")
