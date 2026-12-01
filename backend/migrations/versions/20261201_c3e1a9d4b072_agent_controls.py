"""agent controls (kill switch)

Revision ID: c3e1a9d4b072
Revises: a7751a67c0a8
Create Date: 2026-12-01 09:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "c3e1a9d4b072"
down_revision: str | Sequence[str] | None = "a7751a67c0a8"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table(
        "agent_controls",
        sa.Column("scope", sa.String(length=64), nullable=False),
        sa.Column("paused", sa.Boolean(), nullable=False),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("changed_by_id", sa.Uuid(), nullable=True),
        sa.Column(
            "changed_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["changed_by_id"], ["users.id"], name=op.f("fk_agent_controls_changed_by_id_users")
        ),
        sa.PrimaryKeyConstraint("scope", name=op.f("pk_agent_controls")),
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_table("agent_controls")
