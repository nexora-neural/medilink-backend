"""Contract inputs and responses for confirmed daily fixed-time reminders."""

import re
from datetime import datetime, time
from typing import Literal
from uuid import UUID
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, field_validator, model_validator

from app.modules.medication.enum import DoseStatus, ScheduleStatus
from app.modules.prescriptions.core_models import PrescriptionSource


class ScheduleInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    prescription_item_id: UUID
    timezone: str = Field(min_length=1, max_length=100)
    starts_at: AwareDatetime
    ends_at: AwareDatetime | None = None
    times: list[str] = Field(min_length=1, max_length=24)
    confirmed: Literal[True]

    @field_validator("confirmed", mode="before")
    @classmethod
    def explicit_confirmation(cls, value):
        if value is not True:
            raise ValueError("Explicit confirmation is required.")
        return value

    @field_validator("timezone")
    @classmethod
    def validate_timezone(cls, value):
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError):
            raise ValueError("A valid IANA timezone is required.") from None
        return value

    @field_validator("starts_at", "ends_at", mode="before")
    @classmethod
    def validate_datetime_timezone(cls, value):
        if (
            value is not None
            and not isinstance(value, datetime)
            and (not isinstance(value, str) or "T" not in value.upper())
        ):
            raise ValueError("Use an RFC3339 timestamp with a timezone.")
        return value

    @field_validator("times")
    @classmethod
    def validate_times(cls, values):
        if any(not re.fullmatch(r"([01][0-9]|2[0-3]):[0-5][0-9]:[0-5][0-9]", v) for v in values):
            raise ValueError("Times must use HH:MM:SS format.")
        if len(values) != len(set(values)):
            raise ValueError("Reminder times must not contain duplicates.")
        return sorted(values)

    @model_validator(mode="after")
    def validate_schedule_window(self):
        if self.ends_at is not None and self.ends_at <= self.starts_at:
            raise ValueError("ends_at must follow starts_at.")
        return self


class ScheduleAction(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: ScheduleStatus
    reason: str = Field(min_length=1, max_length=1000)

    @field_validator("reason")
    @classmethod
    def nonblank_reason(cls, value):
        value = value.strip()
        if not value:
            raise ValueError("A reason is required.")
        return value


class ScheduleListQuery(BaseModel):
    model_config = ConfigDict(extra="forbid")

    page: int = Field(default=1, ge=1, le=2147483647)
    page_size: int = Field(default=20, ge=1, le=100)
    status: ScheduleStatus | None = None


class DoseOccurrenceListQuery(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    page: int = Field(default=1, ge=1, le=2147483647)
    page_size: int = Field(default=20, ge=1, le=100)
    from_: AwareDatetime | None = Field(default=None, alias="from")
    to: AwareDatetime | None = None
    status: DoseStatus | None = None

    @model_validator(mode="after")
    def validate_period(self):
        if self.from_ is not None and self.to is not None and self.from_ >= self.to:
            raise ValueError("from must be earlier than to.")
        return self


class SnoozeInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    snoozed_until: AwareDatetime


class DoseOccurrencesRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    schedule_id: UUID
    scheduled_for: AwareDatetime
    status: DoseStatus
    snoozed_until: AwareDatetime | None = None
    created_at: AwareDatetime


class DoseOccurrencesReadPage(BaseModel):
    items: list[DoseOccurrencesRead]
    page: int
    page_size: int
    total: int


class MedicationScheduleRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    prescription_item_id: UUID
    patient_user_id: UUID
    timezone: str
    starts_at: AwareDatetime
    ends_at: AwareDatetime | None
    confirmed_at: AwareDatetime
    status: ScheduleStatus
    created_at: AwareDatetime
    version: int
    previous_schedule_id: UUID | None = None


class ScheduleTimeRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    schedule_id: UUID
    time_of_day: time


class ScheduleDetail(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schedule: MedicationScheduleRead
    times: list[ScheduleTimeRead]
    prescription_source: PrescriptionSource | None = None


class ScheduleDetailPage(BaseModel):
    items: list[ScheduleDetail]
    page: int
    page_size: int
    total: int


class ScheduleErrorResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    code: str
    message: str
    field_errors: dict[str, list[str]]
    request_id: str


class DoseResponseInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    response: Literal["taken", "skipped"]
    reported_taken_at: AwareDatetime | None = None

    @model_validator(mode="after")
    def validate_response(self):
        if (self.response == "taken") != (self.reported_taken_at is not None):
            raise ValueError("Taken requires reported_taken_at; skipped must not include it.")
        return self


class DoseCorrectionInput(DoseResponseInput):
    correction_reason: str = Field(min_length=1, max_length=1000)

    @field_validator("correction_reason")
    @classmethod
    def validate_reason(cls, value):
        if not value.strip():
            raise ValueError("A correction reason is required.")
        return value.strip()


class MedicationLogsRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: UUID
    dose_occurrence_id: UUID
    response: Literal["taken", "skipped"]
    reported_taken_at: datetime | None
    recorded_by: UUID
    recorded_at: datetime
    correction_of_id: UUID | None
    correction_reason: str | None


class MedicationLogsReadPage(BaseModel):
    items: list[MedicationLogsRead]
    page: int
    page_size: int
    total: int


class AdherenceQuery(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    from_: AwareDatetime = Field(alias="from")
    to: AwareDatetime
    include_doses: bool = False

    @model_validator(mode="after")
    def validate_period(self):
        if self.from_ >= self.to:
            raise ValueError("from must be earlier than to.")
        return self


class AdherenceDoseRead(BaseModel):
    id: UUID
    scheduled_for: AwareDatetime
    medicine: str
    response: Literal["taken", "skipped", "unreported"]


class AdherenceRead(BaseModel):
    period_from: AwareDatetime
    period_to: AwareDatetime
    taken: int
    skipped: int
    unreported: int
    eligible: int
    percentage: float | None
    label: Literal["Patient-reported adherence"] = "Patient-reported adherence"
    doses: list[AdherenceDoseRead] | None = None
