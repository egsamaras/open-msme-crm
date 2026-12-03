"""watchlist: companies.watch_status, watch_since, watch_review_date, watch_plan;
PLACE_ON_WATCHLIST and REMOVE_FROM_WATCHLIST actions

Revision ID: c6e8a1f94b27
Revises: b5d9e3f72a14
Create Date: 2026-12-02 22:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "c6e8a1f94b27"
down_revision: str | Sequence[str] | None = "b5d9e3f72a14"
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
    "RESOLVE_SCREENING_HIT",
    "REQUEST_COVENANT_WAIVER",
)
NEW_ACTIONS = (*OLD_ACTIONS, "PLACE_ON_WATCHLIST", "REMOVE_FROM_WATCHLIST")
CHECK = "ck_approval_items_actiontype"
# The actions this revision adds; its downgrade deletes their items.
REMOVED_ACTIONS: tuple[str, ...] = ("PLACE_ON_WATCHLIST", "REMOVE_FROM_WATCHLIST")
WATCH_CHECK = "ck_companies_watchstatus"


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
    # VARCHAR plus a named CHECK, as `str_enum` declares it in the model.
    op.add_column(
        "companies",
        sa.Column("watch_status", sa.String(length=32), server_default="STANDARD", nullable=False),
    )
    op.create_check_constraint(
        op.f(WATCH_CHECK),
        "companies",
        "watch_status IN ('STANDARD', 'WATCH', 'REMEDIAL')",
    )
    op.add_column("companies", sa.Column("watch_since", sa.Date(), nullable=True))
    op.add_column("companies", sa.Column("watch_review_date", sa.Date(), nullable=True))
    op.add_column("companies", sa.Column("watch_plan", sa.Text(), nullable=True))
    op.drop_constraint(op.f(CHECK), "approval_items", type_="check")
    op.create_check_constraint(op.f(CHECK), "approval_items", _check(NEW_ACTIONS))


def downgrade() -> None:
    """Downgrade schema."""
    op.execute(end_runs_sql(REMOVED_ACTIONS))
    op.execute(
        "DELETE FROM approval_items "
        "WHERE action_type IN ('PLACE_ON_WATCHLIST', 'REMOVE_FROM_WATCHLIST')"
    )
    op.drop_constraint(op.f(CHECK), "approval_items", type_="check")
    op.create_check_constraint(op.f(CHECK), "approval_items", _check(OLD_ACTIONS))
    op.drop_column("companies", "watch_plan")
    op.drop_column("companies", "watch_review_date")
    op.drop_column("companies", "watch_since")
    op.drop_constraint(op.f(WATCH_CHECK), "companies", type_="check")
    op.drop_column("companies", "watch_status")
