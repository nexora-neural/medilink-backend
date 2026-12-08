"""Preserve product strength on prescription items and templates."""

from alembic import op
import sqlalchemy as sa

revision = "ml275_prescription_strength"
down_revision = "ml176_merge_evidence_heads"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("prescription_items", sa.Column("strength", sa.Text(), nullable=True))
    op.add_column(
        "prescription_template_items", sa.Column("strength", sa.Text(), nullable=True)
    )


def downgrade() -> None:
    op.drop_column("prescription_template_items", "strength")
    op.drop_column("prescription_items", "strength")
