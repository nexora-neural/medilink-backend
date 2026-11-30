"""Store clinician-authored daily reminder suggestions on prescription items."""

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "ml178_reminder_suggestions"
down_revision = "57c8a3d81f37"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column(
        "prescription_items",
        sa.Column(
            "suggested_reminder_times",
            postgresql.ARRAY(sa.Time(timezone=False)),
            nullable=False,
            server_default=sa.text("'{}'::time[]"),
        ),
    )
    op.create_check_constraint(
        "ck_prescription_item_suggestion_count",
        "prescription_items",
        "cardinality(suggested_reminder_times) <= 4",
    )
    op.create_check_constraint(
        "ck_prescription_item_suggestion_not_null",
        "prescription_items",
        "array_position(suggested_reminder_times, NULL) IS NULL",
    )


def downgrade():
    op.drop_constraint(
        "ck_prescription_item_suggestion_not_null", "prescription_items", type_="check"
    )
    op.drop_constraint("ck_prescription_item_suggestion_count", "prescription_items", type_="check")
    op.drop_column("prescription_items", "suggested_reminder_times")
