"""Request and response schemas for doctor-owned prescription templates."""

from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.modules.prescriptions.enums import (
    PrescriptionTemplateStatus,
    PrescriptionTemplateType,
)
from app.modules.prescriptions.schemas import PrescriptionItemInput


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
    items: list[PrescriptionItemInput]
    created_at: datetime
    updated_at: datetime


class TemplateDetail(BaseModel):
    template: TemplateRead


class TemplatePage(BaseModel):
    items: list[TemplateRead]
    page: int
    page_size: int
    total: int
