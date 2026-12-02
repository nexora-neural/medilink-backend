"""Add correction upload fingerprint."""

from alembic import op
import sqlalchemy as sa

revision = "57c8a3d81f37"
down_revision = "ml154_discard"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "documents",
        sa.Column("upload_fingerprint", sa.CHAR(length=64), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("documents", "upload_fingerprint")
