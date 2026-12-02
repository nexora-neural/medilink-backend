"""Link a separate doctor prescription to reviewed patient evidence."""

import sqlalchemy as sa

from alembic import op

revision = "ml176_link_evidence"
down_revision = "ml156_develop_merge"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("prescriptions", sa.Column("evidence_prescription_id", sa.Uuid()))
    op.create_foreign_key(
        "fk_prescriptions_evidence_prescription",
        "prescriptions",
        "prescriptions",
        ["evidence_prescription_id"],
        ["id"],
        ondelete="RESTRICT",
    )


def downgrade() -> None:
    op.drop_constraint(
        "fk_prescriptions_evidence_prescription", "prescriptions", type_="foreignkey"
    )
    op.drop_column("prescriptions", "evidence_prescription_id")
