"""collateral register: collaterals table; VALUATION_STALE early-warning trigger

Revision ID: a8c4e2f61d39
Revises: f2b6d8a41c57
Create Date: 2026-12-02 18:10:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "a8c4e2f61d39"
down_revision: str | Sequence[str] | None = "f2b6d8a41c57"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

OLD_TRIGGERS = (
    "CASHFLOW_DROP",
    "UTILIZATION_SPIKE",
    "DOC_EXPIRY",
    "BOUNCED_CHEQUES",
    "COVENANT_BREACH",
)
NEW_TRIGGERS = (*OLD_TRIGGERS, "VALUATION_STALE")
CHECK = "ck_early_warning_signals_ewstrigger"


# The downgrade deletes the VALUATION_STALE alerts (the earlier trigger check has no place for
# them). A HIGH one gets an ESCALATE_EWS proposal; one still pending would, approved under the
# earlier code, open a credit review and an RM call for an alert that no longer exists and read
# as applied. So first: end (FAILED) the live runs waiting on a pending escalation that names
# only such alerts and delete those items, as the other revisions do for the items their
# removals orphan (`end_runs_sql`); and drop those alerts from the ids of a pending escalation
# that names others too, which stays for the alerts that remain.
_STALE = """SELECT CAST(e.id AS text) FROM early_warning_signals AS e
    WHERE e.trigger = 'VALUATION_STALE'"""
_STALE_ONLY = f"""a.action_type = 'ESCALATE_EWS' AND a.status = 'PENDING'
  AND jsonb_typeof(a.proposed_payload -> 'signal_ids') = 'array'
  AND jsonb_array_length(a.proposed_payload -> 'signal_ids') > 0
  AND NOT EXISTS (
    SELECT 1 FROM jsonb_array_elements_text(a.proposed_payload -> 'signal_ids') AS x(id)
    WHERE x.id NOT IN ({_STALE})
  )"""
END_STALE_ESCALATION_RUNS = f"""
UPDATE agent_runs SET status = 'FAILED', finished_at = now(), updated_at = now(),
  trace = trace || jsonb_build_array(jsonb_build_object(
    'type', 'error', 'at', to_jsonb(now()),
    'error', 'MigrationDowngrade',
    'message', 'A database downgrade removed the approval item this run waited on; marked failed'
  ))
WHERE status IN ('AWAITING_APPROVAL', 'RUNNING')
  AND id IN (SELECT a.agent_run_id FROM approval_items AS a WHERE {_STALE_ONLY})
"""
DELETE_STALE_ESCALATIONS = f"DELETE FROM approval_items AS a WHERE {_STALE_ONLY}"
STRIP_STALE_SIGNAL_IDS = f"""
UPDATE approval_items AS a
SET proposed_payload = jsonb_set(
    a.proposed_payload,
    '{{signal_ids}}',
    (
      SELECT coalesce(jsonb_agg(to_jsonb(x.id) ORDER BY x.n), '[]'::jsonb)
      FROM jsonb_array_elements_text(a.proposed_payload -> 'signal_ids')
        WITH ORDINALITY AS x(id, n)
      WHERE x.id NOT IN ({_STALE})
    )
)
WHERE a.action_type = 'ESCALATE_EWS' AND a.status = 'PENDING'
  AND jsonb_typeof(a.proposed_payload -> 'signal_ids') = 'array'
  AND EXISTS (
    SELECT 1 FROM jsonb_array_elements_text(a.proposed_payload -> 'signal_ids') AS x(id)
    WHERE x.id IN ({_STALE})
  )
"""


def _check(values: tuple[str, ...]) -> str:
    return "trigger IN (" + ", ".join(f"'{v}'" for v in values) + ")"


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table(
        "collaterals",
        sa.Column("company_id", sa.Uuid(), nullable=False),
        sa.Column("facility_id", sa.Uuid(), nullable=True),
        sa.Column(
            "collateral_type",
            sa.Enum(
                "REAL_ESTATE",
                "CASH_MARGIN",
                "ASSIGNMENT_OF_RECEIVABLES",
                "PERSONAL_GUARANTEE",
                "CORPORATE_GUARANTEE",
                "POST_DATED_CHEQUES",
                name="collateraltype",
                native_enum=False,
                create_constraint=True,
                length=32,
            ),
            nullable=False,
        ),
        sa.Column("description", sa.String(length=255), nullable=False),
        sa.Column("market_value", sa.Numeric(precision=18, scale=2), nullable=False),
        sa.Column("currency", sa.String(length=3), nullable=False),
        sa.Column("valuation_date", sa.Date(), nullable=True),
        sa.Column("valuer", sa.String(length=255), nullable=True),
        sa.Column("charge_registered", sa.Boolean(), nullable=False),
        sa.Column("guarantor_name", sa.String(length=255), nullable=True),
        sa.Column(
            "status",
            sa.Enum(
                "ACTIVE",
                "RELEASED",
                name="collateralstatus",
                native_enum=False,
                create_constraint=True,
                length=32,
            ),
            nullable=False,
        ),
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
        sa.CheckConstraint("market_value >= 0", name=op.f("ck_collaterals_value_non_negative")),
        sa.ForeignKeyConstraint(
            ["company_id"],
            ["companies.id"],
            name=op.f("fk_collaterals_company_id_companies"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["facility_id"],
            ["facilities.id"],
            name=op.f("fk_collaterals_facility_id_facilities"),
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_collaterals")),
    )
    op.create_index(op.f("ix_collaterals_company_id"), "collaterals", ["company_id"], unique=False)
    op.create_index(
        op.f("ix_collaterals_facility_id"), "collaterals", ["facility_id"], unique=False
    )
    op.drop_constraint(op.f(CHECK), "early_warning_signals", type_="check")
    op.create_check_constraint(op.f(CHECK), "early_warning_signals", _check(NEW_TRIGGERS))


def downgrade() -> None:
    """Downgrade schema. An escalation already decided keeps its record (the ids it names point
    at nothing once the alerts go)."""
    op.execute(END_STALE_ESCALATION_RUNS)
    op.execute(DELETE_STALE_ESCALATIONS)
    op.execute(STRIP_STALE_SIGNAL_IDS)
    op.execute("DELETE FROM early_warning_signals WHERE trigger = 'VALUATION_STALE'")
    op.drop_constraint(op.f(CHECK), "early_warning_signals", type_="check")
    op.create_check_constraint(op.f(CHECK), "early_warning_signals", _check(OLD_TRIGGERS))
    op.drop_index(op.f("ix_collaterals_facility_id"), table_name="collaterals")
    op.drop_index(op.f("ix_collaterals_company_id"), table_name="collaterals")
    op.drop_table("collaterals")
