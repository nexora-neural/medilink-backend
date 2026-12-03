"""Merge the linked evidence migration with the develop migration chain."""

revision = "ml176_merge_evidence_heads"
down_revision = ("6da3f7de9315", "ml176_link_evidence")
branch_labels = None
depends_on = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
