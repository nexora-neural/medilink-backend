"""Request and response schemas for doctor-owned prescription templates."""

from datetime import datetime
from decimal import Decimal
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.modules.prescriptions.enums import (
    PrescriptionTemplateStatus,
    PrescriptionTemplateType,
)
from app.modules.prescriptions.schemas import PrescriptionItemInput


class TemplateItemRead(BaseModel):
    """Medication fields returned by a template, without prescription-only reminders."""

    model_config = ConfigDict(extra="forbid")

    medicine_id: UUID | None = None
    medicine_name_snapshot: str = Field(min_length=1, max_length=200)
    strength: str | None = Field(max_length=100)
    dose_text: str = Field(min_length=1, max_length=200)
    route: str | None = Field(default=None, max_length=100)
    frequency: str = Field(min_length=1, max_length=200)
    duration_days: int | None = Field(default=None, ge=1)
    instructions: str | None = Field(default=None, max_length=2000)
    quantity: Decimal | None = Field(default=None, gt=0, max_digits=12, decimal_places=3)
    quantity_unit: Literal["tablet", "capsule", "mL"] | None = None
    is_prn: bool

    @field_validator("medicine_name_snapshot", "dose_text", "frequency")
    @classmethod
    def required_text(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("Value must not be blank.")
        return value

    @field_validator("strength", "route", "instructions")
    @classmethod
    def optional_text(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return value.strip() or None

    @model_validator(mode="after")
    def quantity_pair(self):
        if (self.quantity is None) != (self.quantity_unit is None):
            raise ValueError("quantity and quantity_unit must be supplied together.")
        return self


class TemplateInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=120)
    template_type: PrescriptionTemplateType
    items: list[PrescriptionItemInput] = Field(min_length=1, max_length=100)

    @field_validator("name")
    @classmethod
    def clean_name(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("Name must not be blank.")
        return value


class TemplatePatch(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str | None = Field(default=None, min_length=1, max_length=120)
    items: list[PrescriptionItemInput] | None = Field(default=None, min_length=1, max_length=100)

    @model_validator(mode="after")
    def validate_patch(self):
        if not self.model_fields_set:
            raise ValueError("Supply at least one field.")

        if any(getattr(self, name) is None for name in self.model_fields_set):
            raise ValueError("Fields must not be null.")

        if self.name is not None:
            self.name = self.name.strip()
            if not self.name:
                raise ValueError("Name must not be blank.")

        return self


class TemplateRead(BaseModel):
    id: UUID
    doctor_user_id: UUID
    name: str
    template_type: PrescriptionTemplateType
    status: PrescriptionTemplateStatus
    items: list[TemplateItemRead]
    created_at: datetime
    updated_at: datetime


class TemplateDetail(BaseModel):
    template: TemplateRead


class TemplatePage(BaseModel):
    items: list[TemplateRead]
    page: int
    page_size: int
    total: int
