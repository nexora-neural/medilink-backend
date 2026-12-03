"""merge vaccination and ML-156 develop heads

Revision ID: 6da3f7de9315
Revises: 33663f9ea0ff, ml156_develop_merge
Create Date: 2026-12-02 12:46:27.732698

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '6da3f7de9315'
down_revision: Union[str, Sequence[str], None] = ('33663f9ea0ff', 'ml156_develop_merge')
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    pass


def downgrade() -> None:
    """Downgrade schema."""
    pass
