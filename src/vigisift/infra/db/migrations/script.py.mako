"""${message}

Revision ID: ${up_revision}
Revises: ${down_revision | comma,n}
"""

revision = ${repr(up_revision)}
down_revision: str | None = ${repr(down_revision)}
branch_labels: str | None = ${repr(branch_labels)}
depends_on: str | None = ${repr(depends_on)}


def upgrade() -> None:
    raise NotImplementedError("the change, in SQL: from alembic import op; op.execute(...)")


def downgrade() -> None:
    raise NotImplementedError("the SQL that undoes upgrade()")
