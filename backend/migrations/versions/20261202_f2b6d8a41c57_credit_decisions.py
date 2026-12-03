"""credit decisions: credit_decisions, decision_conditions, companies.next_credit_review

Revision ID: f2b6d8a41c57
Revises: e7a3c5d91b26
Create Date: 2026-12-02 16:05:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = "f2b6d8a41c57"
down_revision: str | Sequence[str] | None = "e7a3c5d91b26"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# An account that already has facilities gets its annual credit review on the next anniversary
# (today or later) of its first facility's start, or a year after a start still ahead, so an
# upgraded database keeps every borrower in the review cycle (the default
# CREDIT_REVIEW_INTERVAL_MONTHS is 12). Deterministic, and spread over the year rather than all
# due at once. Accounts without a facility, or with a date already, are left alone.
BACKFILL_REVIEW = """
UPDATE companies AS c SET next_credit_review = d.due
FROM (
    SELECT company_id, CASE
        WHEN first_start >= CURRENT_DATE THEN CAST(first_start + INTERVAL '1 year' AS date)
        WHEN CAST(first_start + make_interval(years => years) AS date) >= CURRENT_DATE
            THEN CAST(first_start + make_interval(years => years) AS date)
        ELSE CAST(first_start + make_interval(years => years + 1) AS date)
    END AS due
    FROM (
        SELECT company_id, first_start,
            CAST(date_part('year', age(CURRENT_DATE, first_start)) AS integer) AS years
        FROM (
            SELECT company_id, min(start_date) AS first_start
            FROM facilities GROUP BY company_id
        ) AS starts
    ) AS aged
) AS d
WHERE d.company_id = c.id AND c.next_credit_review IS NULL
"""


def _timestamps() -> list[sa.Column]:
    return [
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
    ]


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column("companies", sa.Column("next_credit_review", sa.Date(), nullable=True))
    op.execute(BACKFILL_REVIEW)
    op.create_table(
        "credit_decisions",
        sa.Column("deal_id", sa.Uuid(), nullable=False),
        sa.Column(
            "outcome",
            sa.Enum(
                "APPROVED",
                "APPROVED_WITH_CONDITIONS",
                "DECLINED",
                name="creditoutcome",
                native_enum=False,
                create_constraint=True,
                length=32,
            ),
            nullable=False,
        ),
        sa.Column("approved_amount", sa.Numeric(precision=18, scale=2), nullable=True),
        sa.Column("tenor_months", sa.Integer(), nullable=True),
        sa.Column("rate_pct", sa.Numeric(precision=10, scale=4), nullable=True),
        sa.Column("covenants", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("note", sa.Text(), nullable=False),
        sa.Column("decided_by_id", sa.Uuid(), nullable=False),
        sa.Column("decided_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("facility_id", sa.Uuid(), nullable=True),
        *_timestamps(),
        sa.CheckConstraint(
            "outcome = 'DECLINED' OR (approved_amount IS NOT NULL AND tenor_months IS NOT NULL "
            "AND rate_pct IS NOT NULL)",
            name=op.f("ck_credit_decisions_terms"),
        ),
        sa.CheckConstraint(
            "approved_amount IS NULL OR approved_amount > 0",
            name=op.f("ck_credit_decisions_amount_positive"),
        ),
        sa.CheckConstraint(
            "tenor_months IS NULL OR tenor_months >= 1",
            name=op.f("ck_credit_decisions_tenor_positive"),
        ),
        sa.ForeignKeyConstraint(
            ["deal_id"],
            ["deals.id"],
            name=op.f("fk_credit_decisions_deal_id_deals"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["decided_by_id"], ["users.id"], name=op.f("fk_credit_decisions_decided_by_id_users")
        ),
        sa.ForeignKeyConstraint(
            ["facility_id"],
            ["facilities.id"],
            name=op.f("fk_credit_decisions_facility_id_facilities"),
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_credit_decisions")),
        sa.UniqueConstraint("deal_id", name=op.f("uq_credit_decisions_deal_id")),
    )
    op.create_table(
        "decision_conditions",
        sa.Column("decision_id", sa.Uuid(), nullable=False),
        sa.Column("position", sa.Integer(), nullable=False),
        sa.Column("text", sa.String(length=500), nullable=False),
        sa.Column(
            "status",
            sa.Enum(
                "OPEN",
                "MET",
                name="conditionstatus",
                native_enum=False,
                create_constraint=True,
                length=32,
            ),
            nullable=False,
        ),
        sa.Column("met_by_id", sa.Uuid(), nullable=True),
        sa.Column("met_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("met_note", sa.Text(), nullable=True),
        *_timestamps(),
        sa.ForeignKeyConstraint(
            ["decision_id"],
            ["credit_decisions.id"],
            name=op.f("fk_decision_conditions_decision_id_credit_decisions"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["met_by_id"], ["users.id"], name=op.f("fk_decision_conditions_met_by_id_users")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_decision_conditions")),
    )
    op.create_index(
        op.f("ix_decision_conditions_decision_id"),
        "decision_conditions",
        ["decision_id"],
        unique=False,
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_index(op.f("ix_decision_conditions_decision_id"), table_name="decision_conditions")
    op.drop_table("decision_conditions")
    op.drop_table("credit_decisions")
    op.drop_column("companies", "next_credit_review")
