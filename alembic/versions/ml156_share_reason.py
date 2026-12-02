"""Retain private prescription share revocation reasons."""

import sqlalchemy as sa

from alembic import op

revision = "ml156_share_reason"
down_revision = "ml154_discard"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("prescription_shares", sa.Column("revocation_reason", sa.Text(), nullable=True))


def downgrade():
    connection = op.get_bind()
    if connection.scalar(
        sa.text(
            "SELECT EXISTS (SELECT 1 FROM prescription_shares WHERE revocation_reason IS NOT NULL)"
        )
    ):
        raise RuntimeError("Retained revocation reasons prevent destructive downgrade.")
    op.drop_column("prescription_shares", "revocation_reason")
