"""merge ML-172 and ML-178 migration heads

Revision ID: eafa5941f515
Revises: ml172_template_history, ml178_reminder_suggestions
Create Date: 2026-12-01 09:49:57.734469

"""

from collections.abc import Sequence

# revision identifiers, used by Alembic.
revision: str = "eafa5941f515"
down_revision: str | Sequence[str] | None = (
    "ml172_template_history",
    "ml178_reminder_suggestions",
)
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    pass


def downgrade() -> None:
    """Downgrade schema."""
    pass
