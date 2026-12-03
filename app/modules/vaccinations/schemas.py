
"""Pydantic request and response schemas for vaccination records."""

from datetime import date, datetime
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

VaccineName = Annotated[str, Field(min_length=1, max_length=200)]
DoseDetails = Annotated[str, Field(max_length=200)]
Notes = Annotated[str, Field(max_length=2000)]
CorrectionReason = Annotated[str, Field(min_length=1, max_length=1000)]

RecordSource = Literal[
    "patient",
    "doctor",
    "pharmacist",
    "lab_staff",
    "approved_external_system",
    "admin",
]


class VaccinationInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    consultation_id: UUID
    vaccine_name: VaccineName
    administered_on: date
    dose_details: DoseDetails | None = None
    next_dose_on: date | None = None
    notes: Notes | None = None

    @field_validator(
        "consultation_id",
        "dose_details",
        "next_dose_on",
        "notes",
        mode="before",
    )
    @classmethod
    def reject_explicit_null(cls, value):
        if value is None:
            raise ValueError("Omit this field when it does not apply.")
        return value

    @field_validator("vaccine_name")
    @classmethod
    def clean_vaccine_name(cls, value):
        if not value.strip():
            raise ValueError("Vaccine name cannot be blank.")
        return value.strip()

    @field_validator("dose_details")
    @classmethod
    def clean_dose_details(cls, value):
        return value.strip() if value is not None else value

    @field_validator("notes")
    @classmethod
    def clean_notes(cls, value):
        return value.strip() if value is not None else value

    @model_validator(mode="after")
    def validate_dose_date(self):
        if (
            self.next_dose_on is not None
            and self.next_dose_on < self.administered_on
        ):
            raise ValueError("next_dose_on cannot be before administered_on.")
        return self


class VaccinationVersionInput(VaccinationInput):
    reason: CorrectionReason

    @field_validator("reason")
    @classmethod
    def clean_reason(cls, value):
        if not value.strip():
            raise ValueError("A nonblank reason is required.")
        return value.strip()


class VaccinationsRead(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        from_attributes=True,
    )

    id: UUID
    patient_user_id: UUID
    vaccine_name: str
    administered_on: date
    dose_details: str | None = None
    next_dose_on: date | None = None
    recorded_by: UUID
    source: RecordSource
    organization_id: UUID | None = None
    notes: str | None = None
    created_at: datetime
    supersedes_id: UUID | None = None
    correction_reason: str | None = None


class VaccinationsReadPage(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        from_attributes=True,
    )

    items: list[VaccinationsRead]
    page: int
    page_size: int
    total: int
