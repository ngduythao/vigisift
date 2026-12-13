"""Baseline: the schema before migrations (v0001_baseline.sql).

Revision ID: 0001
Revises:
"""

import pathlib

from alembic import op

revision = "0001"
down_revision: str | None = None
branch_labels: str | None = None
depends_on: str | None = None


def upgrade() -> None:
    sql = pathlib.Path(__file__).with_suffix(".sql").read_text()
    # Comments first, statements after: a ; inside a comment would cut a statement in two.
    code = "\n".join(line for line in sql.splitlines() if not line.strip().startswith("--"))
    for statement in code.split(";"):
        if statement.strip():
            op.execute(statement)


def downgrade() -> None:
    raise NotImplementedError("the baseline can't be undone: restore a backup instead")
