"""renewals: deals.renews_facility_id and one open renewal deal per facility

Revision ID: a3d7f1c95e60
Revises: c6e8a1f94b27
Create Date: 2026-12-02 23:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "a3d7f1c95e60"
down_revision: str | Sequence[str] | None = "c6e8a1f94b27"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

INDEX = "uq_deals_open_renewal"
FK = "fk_deals_renews_facility_id_facilities"


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column("deals", sa.Column("renews_facility_id", sa.Uuid(), nullable=True))
    op.create_foreign_key(
        op.f(FK), "deals", "facilities", ["renews_facility_id"], ["id"], ondelete="SET NULL"
    )
    op.create_index(
        INDEX,
        "deals",
        ["renews_facility_id"],
        unique=True,
        postgresql_where=sa.text(
            "renews_facility_id IS NOT NULL AND stage NOT IN ('DISBURSED', 'LOST')"
        ),
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_index(INDEX, table_name="deals")
    op.drop_constraint(op.f(FK), "deals", type_="foreignkey")
    op.drop_column("deals", "renews_facility_id")
