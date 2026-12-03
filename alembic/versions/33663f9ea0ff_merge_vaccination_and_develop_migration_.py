"""merge vaccination and develop migration heads

Revision ID: 33663f9ea0ff
Revises: ml154_discard, 72320359d55c
Create Date: 2026-11-29 23:26:53.926282

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '33663f9ea0ff'
down_revision: Union[str, Sequence[str], None] = ('ml154_discard', '72320359d55c')
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    pass


def downgrade() -> None:
    """Downgrade schema."""
    pass
