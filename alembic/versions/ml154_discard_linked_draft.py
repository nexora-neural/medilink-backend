"""Permit retained cancellation of unissued linked drafts, without clinical issue."""

import sqlalchemy as sa

from alembic import op

revision = "ml154_discard"
down_revision = "ml154_lifecycle"
branch_labels = None
depends_on = None

BASE_ISSUE_CHECK = (
    "status NOT IN ('active','completed','discontinued','cancelled','superseded') "
    "OR issued_at IS NOT NULL"
)
BASE_ACTION_CHECK = (
    "action IN ('version','renewal','reissue','cancel','discontinue','complete','superseded')"
)


def _checks(issue, action):
    op.drop_constraint(op.f("ck_prescription_issue_time"), "prescriptions", type_="check")
    op.create_check_constraint(op.f("ck_prescription_issue_time"), "prescriptions", issue)
    name = op.f("ck_prescription_lifecycle_events_prescription_lifecycle_action")
    op.drop_constraint(name, "prescription_lifecycle_events", type_="check")
    op.create_check_constraint(name, "prescription_lifecycle_events", action)


def upgrade():
    _checks(
        BASE_ISSUE_CHECK + " OR (status = 'cancelled' AND previous_prescription_id IS NOT NULL)",
        "action IN ('version','renewal','reissue','cancel','discontinue','complete',"
        "'superseded','discard')",
    )


def downgrade():
    # Never fake an issue timestamp, erase retained reasons or rewrite records
    # merely to restore the older constraint.
    retained = op.get_bind().scalar(
        sa.text(
            "SELECT EXISTS (SELECT 1 FROM prescriptions WHERE status = 'cancelled' "
            "AND issued_at IS NULL) OR EXISTS (SELECT 1 FROM prescription_lifecycle_events "
            "WHERE action = 'discard')"
        )
    )
    if retained:
        raise RuntimeError("Retained discarded drafts prevent downgrade; preserve their history.")
    _checks(BASE_ISSUE_CHECK, BASE_ACTION_CHECK)
