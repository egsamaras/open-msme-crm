"""owner nationality optional: an owner added by a KYB register update has none recorded

Screening lowers no score on nationality, and the register an owner comes from does not state
it, so an owner added that way is stored with no nationality rather than the company's country.

Revision ID: b9e4c7a2d815
Revises: a3d7f1c95e60
Create Date: 2026-12-02 23:30:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "b9e4c7a2d815"
down_revision: str | Sequence[str] | None = "a3d7f1c95e60"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    op.alter_column(
        "beneficial_owners", "nationality", existing_type=sa.String(length=2), nullable=True
    )


def downgrade() -> None:
    """Downgrade schema: owners with no nationality take their company's country."""
    op.execute(
        "UPDATE beneficial_owners AS o SET nationality = c.country FROM companies AS c "
        "WHERE o.company_id = c.id AND o.nationality IS NULL"
    )
    op.alter_column(
        "beneficial_owners", "nationality", existing_type=sa.String(length=2), nullable=False
    )
