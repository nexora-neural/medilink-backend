"""ML-156: merge current develop migration heads

Revision ID: ml156_develop_merge
Revises: eafa5941f515, f3176d160fa4
Create Date: 2026-12-01 22:45:07.491848

"""
from collections.abc import Sequence

# revision identifiers, used by Alembic.
revision: str = 'ml156_develop_merge'
down_revision: str | Sequence[str] | None = ('eafa5941f515', 'f3176d160fa4')
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    pass


def downgrade() -> None:
    """Downgrade schema."""
    pass
