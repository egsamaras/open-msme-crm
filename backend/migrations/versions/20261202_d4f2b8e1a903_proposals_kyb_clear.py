"""proposals: agent_runs.subject_key, one live run per subject, CLEAR_KYB_FLAG

Revision ID: d4f2b8e1a903
Revises: c3e1a9d4b072
Create Date: 2026-12-02 09:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "d4f2b8e1a903"
down_revision: str | Sequence[str] | None = "c3e1a9d4b072"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

OLD_ACTIONS = (
    "SEND_EMAIL",
    "CREATE_TASK",
    "ESCALATE_EWS",
    "SUBMIT_CAM",
    "FLAG_KYB",
    "UPDATE_KYB_RECORD",
)
NEW_ACTIONS = (*OLD_ACTIONS, "CLEAR_KYB_FLAG")
CHECK = "ck_approval_items_actiontype"
# The actions this revision adds; its downgrade deletes their items.
REMOVED_ACTIONS: tuple[str, ...] = ("CLEAR_KYB_FLAG",)


def _check(values: tuple[str, ...]) -> str:
    return "action_type IN (" + ", ".join(f"'{v}'" for v in values) + ")"


def _fail_runs_sql(message: str, where: str) -> str:
    """End, FAILED with a `MigrationDowngrade` trace event, the live runs `where` picks."""
    return (
        "UPDATE agent_runs SET status = 'FAILED', finished_at = now(), updated_at = now(), "
        "trace = trace || jsonb_build_array(jsonb_build_object("
        "'type', 'error', 'at', to_jsonb(now()), "
        "'error', 'MigrationDowngrade', "
        f"'message', '{message}')) "
        f"WHERE status IN ('AWAITING_APPROVAL', 'RUNNING') AND {where}"
    )


def end_runs_sql(actions: tuple[str, ...]) -> str:
    """End, FAILED, the live runs that own items of `actions`, before the downgrade deletes those
    items: a run left AWAITING_APPROVAL with no item would never be freed (only a decision on its
    item moves it on) and would hold its subject (`uq_agent_runs_inflight_subject`) for good."""
    listed = ", ".join(f"'{a}'" for a in actions)
    return _fail_runs_sql(
        "A database downgrade removed the approval item this run waited on; marked failed",
        f"id IN (SELECT agent_run_id FROM approval_items WHERE action_type IN ({listed}))",
    )


# The `proposal` agent is new in this batch. Besides the actions the batch adds, it proposes
# CREATE_TASK (renewal and annual-review preparation tasks), an action the older code knows, so no
# revision's action removal ends those runs. The older code has no `proposal` graph to resume:
# approving such an item would fail the run and apply nothing while the item reads APPROVED. So
# the downgrade ends every live proposal run and deletes the items still waiting for a decision.
PROPOSAL_AGENT = "proposal"
END_PROPOSAL_RUNS_SQL = _fail_runs_sql(
    "A database downgrade removed the proposal agent this run belongs to; marked failed",
    f"agent_name = '{PROPOSAL_AGENT}'",
)
DELETE_PROPOSAL_ITEMS_SQL = (
    "DELETE FROM approval_items WHERE status = 'PENDING' AND agent_run_id IN "
    f"(SELECT id FROM agent_runs WHERE agent_name = '{PROPOSAL_AGENT}')"
)


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column("agent_runs", sa.Column("subject_key", sa.String(length=255), nullable=True))
    op.create_index(
        "uq_agent_runs_inflight_subject",
        "agent_runs",
        ["agent_name", "subject_key"],
        unique=True,
        postgresql_where=sa.text(
            "subject_key IS NOT NULL AND status IN ('RUNNING', 'AWAITING_APPROVAL')"
        ),
    )
    op.drop_constraint(op.f(CHECK), "approval_items", type_="check")
    op.create_check_constraint(op.f(CHECK), "approval_items", _check(NEW_ACTIONS))


def downgrade() -> None:
    """Downgrade schema."""
    op.execute(end_runs_sql(REMOVED_ACTIONS))
    op.execute("DELETE FROM approval_items WHERE action_type = 'CLEAR_KYB_FLAG'")
    op.execute(END_PROPOSAL_RUNS_SQL)
    op.execute(DELETE_PROPOSAL_ITEMS_SQL)
    op.drop_constraint(op.f(CHECK), "approval_items", type_="check")
    op.create_check_constraint(op.f(CHECK), "approval_items", _check(OLD_ACTIONS))
    op.drop_index("uq_agent_runs_inflight_subject", table_name="agent_runs")
    op.drop_column("agent_runs", "subject_key")
