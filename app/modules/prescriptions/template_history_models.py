"""Retained private snapshots for doctor-owned prescription templates."""

from datetime import datetime
from uuid import UUID

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Index, Text, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.database.base import Base


class PrescriptionTemplateHistory(Base):
    __tablename__ = "prescription_template_history"
    __table_args__ = (
        CheckConstraint(
            "action IN ('created', 'updated', 'archived')", name="template_history_action"
        ),
        CheckConstraint(
            "(action = 'archived' AND reason IS NOT NULL "
            "AND length(btrim(reason)) BETWEEN 1 AND 1000) "
            "OR (action <> 'archived' AND reason IS NULL)",
            name="template_history_reason",
        ),
        Index("ix_template_history_template", "template_id", "created_at", "id"),
    )
    id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True), primary_key=True, server_default=text("gen_random_uuid()")
    )
    template_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("prescription_templates.id", ondelete="RESTRICT")
    )
    actor_user_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="RESTRICT")
    )
    action: Mapped[str] = mapped_column(Text)
    reason: Mapped[str | None] = mapped_column(Text)
    before_snapshot: Mapped[dict | None] = mapped_column(JSONB)
    after_snapshot: Mapped[dict] = mapped_column(JSONB)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=text("now()")
    )
