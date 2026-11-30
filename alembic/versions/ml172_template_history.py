"""Retain template content history and private archive reasons."""

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "ml172_template_history"
down_revision = "57c8a3d81f37"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "prescription_template_history",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            primary_key=True,
            server_default=sa.text("gen_random_uuid()"),
        ),
        sa.Column(
            "template_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("prescription_templates.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column(
            "actor_user_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("action", sa.Text(), nullable=False),
        sa.Column("reason", sa.Text()),
        sa.Column("before_snapshot", postgresql.JSONB()),
        sa.Column("after_snapshot", postgresql.JSONB(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.CheckConstraint(
            "action IN ('created', 'updated', 'archived')",
            name=op.f("ck_prescription_template_history_template_history_action"),
        ),
        sa.CheckConstraint(
            "(action = 'archived' AND reason IS NOT NULL "
            "AND length(btrim(reason)) BETWEEN 1 AND 1000) "
            "OR (action <> 'archived' AND reason IS NULL)",
            name=op.f("ck_prescription_template_history_template_history_reason"),
        ),
    )
    op.create_index(
        "ix_template_history_template",
        "prescription_template_history",
        ["template_id", "created_at", "id"],
    )
    op.execute("""
        CREATE FUNCTION prevent_template_history_mutation() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            RAISE EXCEPTION 'Template history is append-only';
        END;
        $$
    """)
    op.execute("""
        CREATE TRIGGER template_history_immutable
        BEFORE UPDATE OR DELETE OR TRUNCATE ON prescription_template_history
        FOR EACH STATEMENT EXECUTE FUNCTION prevent_template_history_mutation()
    """)


def downgrade():
    # Refuse to erase retained content or private reasons during a rollback.
    if op.get_bind().scalar(sa.text("SELECT EXISTS (SELECT 1 FROM prescription_template_history)")):
        raise RuntimeError("Cannot downgrade while retained template history exists.")
    op.drop_table("prescription_template_history")
    op.execute("DROP FUNCTION prevent_template_history_mutation()")
