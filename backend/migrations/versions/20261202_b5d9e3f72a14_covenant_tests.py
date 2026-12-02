"""covenant testing calendar: covenant_tests and covenant_waivers; covenant frequency backfill;
REQUEST_COVENANT_WAIVER action

Revision ID: b5d9e3f72a14
Revises: a8c4e2f61d39
Create Date: 2026-12-02 20:30:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "b5d9e3f72a14"
down_revision: str | Sequence[str] | None = "a8c4e2f61d39"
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
)
NEW_ACTIONS = (*OLD_ACTIONS, "REQUEST_COVENANT_WAIVER")
CHECK = "ck_approval_items_actiontype"
# The actions this revision adds; its downgrade deletes their items.
REMOVED_ACTIONS: tuple[str, ...] = ("REQUEST_COVENANT_WAIVER",)

# A covenant-breach alert raised before the testing calendar cites [facility, snapshot]; the rule
# now cites [facility, covenant test] and matches open alerts by those ids, so an old alert would
# never be matched again: the next scan would raise a duplicate, and a waiver (which resolves the
# alerts citing its test) would leave the old one open, holding the account on the watchlist.
# Close every OPEN old-form one as superseded; the first scan re-raises the breaches still current.
# The migration can't extend the audit hash chain, so each closed one is tagged
# (`legacy_superseded`) and the first scan writes its audit event and drops the tag
# (`app.agents.graphs.ews._audit_superseded_breaches`).
# An INVESTIGATING one was escalated already (a credit review and an RM call are open for it),
# and so was an OPEN one that an ESCALATE_EWS approval names (pending, or rejected: the old scan
# proposed one per new high breach, and the alert stays OPEN until it is approved). Either keeps
# its status and is tagged with its facility (`legacy_facility_id`), and the first scan that finds
# a breach on that facility adopts it (cites the covenant test) instead of raising a new alert
# and a second escalation (`app.agents.graphs.ews._legacy_breach`): the adopted alert is the one
# the escalation names, so `_ever_escalated` holds and its detection date (the watchlist's
# 30-day clock) is kept.
SUPERSEDED_NOTE = (
    "Superseded: raised by the covenant rule before covenant tests were recorded; the scan "
    "raises a breach that still stands against its covenant test."
)
LEGACY_SUPERSEDED = "legacy_superseded"
LEGACY_FACILITY = "legacy_facility_id"
_OLD_FORM = """s.trigger = 'COVENANT_BREACH'
  AND NOT EXISTS (
    SELECT 1 FROM covenant_tests AS t
    WHERE jsonb_exists(s.metrics -> 'source_record_ids', CAST(t.id AS text))
  )"""
SUPERSEDE_OLD_BREACHES = f"""
UPDATE early_warning_signals AS s
SET status = 'RESOLVED', resolved_at = now(), updated_at = now(),
    resolution_note = '{SUPERSEDED_NOTE}',
    metrics = coalesce(s.metrics, '{{}}'::jsonb) || jsonb_build_object('{LEGACY_SUPERSEDED}', true)
WHERE s.status = 'OPEN' AND {_OLD_FORM}
  AND NOT coalesce(jsonb_exists(s.metrics, '{LEGACY_FACILITY}'), false)
"""
_ESCALATED = """EXISTS (
    SELECT 1 FROM approval_items AS a
    WHERE a.action_type = 'ESCALATE_EWS'
      AND a.proposed_payload
        @> jsonb_build_object('signal_ids', jsonb_build_array(CAST(s.id AS text)))
  )"""
# Run before SUPERSEDE_OLD_BREACHES, which leaves the tagged ones alone.
TAG_INVESTIGATING_BREACHES = f"""
UPDATE early_warning_signals AS s
SET updated_at = now(),
    metrics = s.metrics || jsonb_build_object(
        '{LEGACY_FACILITY}', s.metrics -> 'source_record_ids' ->> 0
    )
WHERE (s.status = 'INVESTIGATING' OR (s.status = 'OPEN' AND {_ESCALATED}))
  AND {_OLD_FORM}
  AND jsonb_typeof(s.metrics -> 'source_record_ids') = 'array'
"""

# The mirror case on the way down: the earlier code's covenant rule cites [facility, latest
# monthly snapshot] and matches open alerts by those ids, so an unresolved alert citing a covenant
# test would never be matched again, and the first old scan would raise a duplicate HIGH breach
# and propose a second escalation. Rewrite each unresolved new-form alert (OPEN or INVESTIGATING)
# to cite [facility, the company's latest monthly snapshot], so the old rule adopts it (keeping
# its escalation and detection date). One whose company has no monthly snapshot can't be matched
# by the old rule, which raises nothing there either: an OPEN one is closed as superseded, and an
# INVESTIGATING one (an escalation in progress) is left for a person to resolve.
DOWNGRADE_NOTE = (
    "Superseded: raised against a covenant test, which a database downgrade removed; the "
    "earlier covenant rule raises a breach that still stands."
)
_NEW_FORM = """s.trigger = 'COVENANT_BREACH'
  AND EXISTS (
    SELECT 1 FROM covenant_tests AS t
    WHERE jsonb_exists(s.metrics -> 'source_record_ids', CAST(t.id AS text))
  )"""
_LATEST_MONTHLY = """(
    SELECT CAST(fs.id AS text) FROM financial_snapshots AS fs
    WHERE fs.company_id = s.company_id AND fs.period_type = 'MONTHLY'
    ORDER BY fs.period_end DESC LIMIT 1
  )"""
REWRITE_NEW_BREACHES = f"""
UPDATE early_warning_signals AS s
SET updated_at = now(),
    metrics = jsonb_set(
        s.metrics,
        '{{source_record_ids}}',
        jsonb_build_array(s.metrics -> 'source_record_ids' ->> 0, {_LATEST_MONTHLY})
    )
WHERE s.status IN ('OPEN', 'INVESTIGATING') AND {_NEW_FORM}
  AND jsonb_typeof(s.metrics -> 'source_record_ids') = 'array'
  AND {_LATEST_MONTHLY} IS NOT NULL
"""
# Run after REWRITE_NEW_BREACHES: what is still new-form has no monthly snapshot to cite.
SUPERSEDE_NEW_BREACHES = f"""
UPDATE early_warning_signals AS s
SET status = 'RESOLVED', resolved_at = now(), updated_at = now(),
    resolution_note = '{DOWNGRADE_NOTE}'
WHERE s.status = 'OPEN' AND {_NEW_FORM}
"""

# A covenant without a frequency is tested quarterly; write it down on every stored covenant.
BACKFILL = """
UPDATE {table} SET covenants = (
    SELECT jsonb_agg(
        CASE WHEN c ? 'frequency' THEN c ELSE c || '{{"frequency": "QUARTERLY"}}'::jsonb END
        ORDER BY n
    )
    FROM jsonb_array_elements(covenants) WITH ORDINALITY AS t(c, n)
)
WHERE jsonb_typeof(covenants) = 'array' AND jsonb_array_length(covenants) > 0
"""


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
        "covenant_waivers",
        sa.Column("facility_id", sa.Uuid(), nullable=False),
        sa.Column("covenant_key", sa.String(length=64), nullable=False),
        sa.Column("valid_from", sa.Date(), nullable=False),
        sa.Column("valid_until", sa.Date(), nullable=False),
        sa.Column("approval_item_id", sa.Uuid(), nullable=True),
        sa.Column("approved_by_id", sa.Uuid(), nullable=True),
        sa.Column("note", sa.Text(), nullable=False),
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
        sa.CheckConstraint("valid_until >= valid_from", name=op.f("ck_covenant_waivers_window")),
        sa.ForeignKeyConstraint(
            ["approval_item_id"],
            ["approval_items.id"],
            name=op.f("fk_covenant_waivers_approval_item_id_approval_items"),
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["approved_by_id"],
            ["users.id"],
            name=op.f("fk_covenant_waivers_approved_by_id_users"),
        ),
        sa.ForeignKeyConstraint(
            ["facility_id"],
            ["facilities.id"],
            name=op.f("fk_covenant_waivers_facility_id_facilities"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_covenant_waivers")),
        sa.UniqueConstraint("approval_item_id", name=op.f("uq_covenant_waivers_approval_item_id")),
    )
    op.create_index(
        op.f("ix_covenant_waivers_facility_id"), "covenant_waivers", ["facility_id"], unique=False
    )
    op.create_table(
        "covenant_tests",
        sa.Column("facility_id", sa.Uuid(), nullable=False),
        sa.Column("covenant_key", sa.String(length=64), nullable=False),
        sa.Column("test_date", sa.Date(), nullable=False),
        sa.Column("metric", sa.String(length=32), nullable=False),
        sa.Column("operator", sa.String(length=2), nullable=False),
        sa.Column("threshold", sa.Numeric(precision=10, scale=4), nullable=False),
        sa.Column("value", sa.Numeric(precision=10, scale=4), nullable=True),
        sa.Column(
            "status",
            sa.Enum(
                "PASSED",
                "BREACHED",
                "WAIVED",
                "NOT_TESTABLE",
                name="covenantteststatus",
                native_enum=False,
                create_constraint=True,
                length=32,
            ),
            nullable=False,
        ),
        sa.Column("waiver_id", sa.Uuid(), nullable=True),
        sa.Column("tested_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.ForeignKeyConstraint(
            ["facility_id"],
            ["facilities.id"],
            name=op.f("fk_covenant_tests_facility_id_facilities"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["waiver_id"],
            ["covenant_waivers.id"],
            name=op.f("fk_covenant_tests_waiver_id_covenant_waivers"),
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_covenant_tests")),
        sa.UniqueConstraint(
            "facility_id",
            "covenant_key",
            "test_date",
            name=op.f("uq_covenant_tests_facility_id"),
        ),
    )
    op.create_index(
        op.f("ix_covenant_tests_facility_id"), "covenant_tests", ["facility_id"], unique=False
    )
    op.execute(BACKFILL.format(table="facilities"))
    op.execute(BACKFILL.format(table="credit_decisions"))
    op.execute(TAG_INVESTIGATING_BREACHES)
    op.execute(SUPERSEDE_OLD_BREACHES)
    op.drop_constraint(op.f(CHECK), "approval_items", type_="check")
    op.create_check_constraint(op.f(CHECK), "approval_items", _check(NEW_ACTIONS))


def downgrade() -> None:
    """Downgrade schema. The `frequency` keys stay on stored covenants: earlier code ignores
    them, and booking (step C) writes them too."""
    op.execute(end_runs_sql(REMOVED_ACTIONS))
    op.execute("DELETE FROM approval_items WHERE action_type = 'REQUEST_COVENANT_WAIVER'")
    op.drop_constraint(op.f(CHECK), "approval_items", type_="check")
    op.create_check_constraint(op.f(CHECK), "approval_items", _check(OLD_ACTIONS))
    # Before covenant_tests goes: both find the new-form alerts by the test ids they cite.
    op.execute(REWRITE_NEW_BREACHES)
    op.execute(SUPERSEDE_NEW_BREACHES)
    op.drop_index(op.f("ix_covenant_tests_facility_id"), table_name="covenant_tests")
    op.drop_table("covenant_tests")
    op.drop_index(op.f("ix_covenant_waivers_facility_id"), table_name="covenant_waivers")
    op.drop_table("covenant_waivers")
