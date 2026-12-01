"""ML-156: Merge concurrent migration heads

Revision ID: f3176d160fa4
Revises: 57c8a3d81f37, ml156_share_reason
Create Date: 2026-11-30 14:08:47.993214

"""
from collections.abc import Sequence

# revision identifiers, used by Alembic.
revision: str = 'f3176d160fa4'
down_revision: str | Sequence[str] | None = ('57c8a3d81f37', 'ml156_share_reason')
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    pass


def downgrade() -> None:
    """Downgrade schema."""
    pass
