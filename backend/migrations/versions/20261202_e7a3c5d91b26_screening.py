"""screening: screening_results, RESOLVE_SCREENING_HIT

Revision ID: e7a3c5d91b26
Revises: d4f2b8e1a903
Create Date: 2026-12-02 14:27:38.662764

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = "e7a3c5d91b26"
down_revision: str | Sequence[str] | None = "d4f2b8e1a903"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

OLD_ACTIONS = (
    "SEND_EMAIL",
    "CREATE_TASK",
    "ESCALATE_EWS",
    "SUBMIT_CAM",
    "FLAG_KYB",
    "UPDATE_KYB_RECORD",
    "CLEAR_KYB_FLAG",
)
NEW_ACTIONS = (*OLD_ACTIONS, "RESOLVE_SCREENING_HIT")
CHECK = "ck_approval_items_actiontype"
# The actions this revision adds; its downgrade deletes their items.
REMOVED_ACTIONS: tuple[str, ...] = ("RESOLVE_SCREENING_HIT",)


def _check(values: tuple[str, ...]) -> str:
    return "action_type IN (" + ", ".join(f"'{v}'" for v in values) + ")"


def end_runs_sql(actions: tuple[str, ...]) -> str:
    """End, FAILED, the live runs that own items of `actions`, before the downgrade deletes those
    items: a run left AWAITING_APPROVAL with no item would never be freed (only a decision on its
    item moves it on) and would hold its subject (`uq_agent_runs_inflight_subject`) for good."""
    listed = ", ".join(f"'{a}'" for a in actions)
    return (
        "UPDATE agent_runs SET status = 'FAILED', finished_at = now(), updated_at = now(), "
        "trace = trace || jsonb_build_array(jsonb_build_object("
        "'type', 'error', 'at', to_jsonb(now()), "
        "'error', 'MigrationDowngrade', "
        "'message', 'A database downgrade removed the approval item this run waited on; "
        "marked failed')) "
        "WHERE status IN ('AWAITING_APPROVAL', 'RUNNING') AND id IN "
        f"(SELECT agent_run_id FROM approval_items WHERE action_type IN ({listed}))"
    )


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table(
        "screening_results",
        sa.Column("company_id", sa.Uuid(), nullable=False),
        sa.Column("owner_id", sa.Uuid(), nullable=False),
        sa.Column(
            "list_type",
            sa.Enum(
                "SANCTIONS",
                "PEP",
                name="screeninglist",
                native_enum=False,
                create_constraint=True,
                length=32,
            ),
            nullable=False,
        ),
        sa.Column("entry_id", sa.String(length=50), nullable=False),
        sa.Column("entry_name", sa.String(length=255), nullable=False),
        sa.Column("score", sa.Numeric(precision=5, scale=2), nullable=False),
        sa.Column("matched_fields", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column(
            "status",
            sa.Enum(
                "POSSIBLE_MATCH",
                "CONFIRMED_HIT",
                "FALSE_POSITIVE",
                name="screeningresultstatus",
                native_enum=False,
                create_constraint=True,
                length=32,
            ),
            nullable=False,
        ),
        sa.Column("screened_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("resolved_by_id", sa.Uuid(), nullable=True),
        sa.Column("resolved_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("approval_item_id", sa.Uuid(), nullable=True),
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
        sa.ForeignKeyConstraint(
            ["approval_item_id"],
            ["approval_items.id"],
            name=op.f("fk_screening_results_approval_item_id_approval_items"),
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["company_id"],
            ["companies.id"],
            name=op.f("fk_screening_results_company_id_companies"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["owner_id"],
            ["beneficial_owners.id"],
            name=op.f("fk_screening_results_owner_id_beneficial_owners"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["resolved_by_id"], ["users.id"], name=op.f("fk_screening_results_resolved_by_id_users")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_screening_results")),
        sa.UniqueConstraint(
            "owner_id", "list_type", "entry_id", name=op.f("uq_screening_results_owner_id")
        ),
    )
    op.create_index(
        op.f("ix_screening_results_company_id"), "screening_results", ["company_id"], unique=False
    )
    op.create_index(
        op.f("ix_screening_results_owner_id"), "screening_results", ["owner_id"], unique=False
    )
    op.drop_constraint(op.f(CHECK), "approval_items", type_="check")
    op.create_check_constraint(op.f(CHECK), "approval_items", _check(NEW_ACTIONS))


def downgrade() -> None:
    """Downgrade schema."""
    op.execute(end_runs_sql(REMOVED_ACTIONS))
    op.execute("DELETE FROM approval_items WHERE action_type = 'RESOLVE_SCREENING_HIT'")
    op.drop_constraint(op.f(CHECK), "approval_items", type_="check")
    op.create_check_constraint(op.f(CHECK), "approval_items", _check(OLD_ACTIONS))
    op.drop_index(op.f("ix_screening_results_owner_id"), table_name="screening_results")
    op.drop_index(op.f("ix_screening_results_company_id"), table_name="screening_results")
    op.drop_table("screening_results")
