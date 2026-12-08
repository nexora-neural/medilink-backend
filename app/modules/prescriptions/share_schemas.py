"""ML-156 contract input and response models."""

from datetime import date, datetime
from decimal import Decimal
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field


class ShareInput(BaseModel):
    model_config = ConfigDict(extra="forbid", from_attributes=True)
    prescription_id: UUID


class ClaimInput(BaseModel):
    model_config = ConfigDict(extra="forbid", from_attributes=True)
    claim_token: str = Field(min_length=1, max_length=256)
    organization_id: UUID


class PrescriptionSharesRead(BaseModel):
    model_config = ConfigDict(extra="forbid", from_attributes=True)
    id: UUID
    prescription_id: UUID
    patient_user_id: UUID
    status: Literal["created", "claimed", "confirmed", "expired", "revoked"]
    claim_expires_at: datetime
    claimed_by: UUID | None = None
    claimed_organization_id: UUID | None = None
    claimed_at: datetime | None = None
    confirmed_at: datetime | None = None
    confirmed_access_expires_at: datetime | None = None
    revoked_at: datetime | None = None
    created_at: datetime


class ProfessionalIdentity(BaseModel):
    model_config = ConfigDict(extra="forbid", from_attributes=True)
    user_id: UUID
    display_name: str
    role: Literal["doctor", "pharmacist", "lab_staff"]
    verification_status: str
    organization_id: UUID | None = None
    organization_name: str | None = None


class PatientIdentity(BaseModel):
    model_config = ConfigDict(extra="forbid", from_attributes=True)
    patient_user_id: UUID
    display_name: str
    date_of_birth: date | None = None


class PrescriptionItemsRead(BaseModel):
    model_config = ConfigDict(extra="forbid", from_attributes=True)
    id: UUID
    prescription_id: UUID
    medicine_id: UUID | None = None
    medicine_name_snapshot: str
    strength: str | None
    dose_text: str
    route: str | None = None
    frequency: str
    duration_days: int | None = None
    instructions: str | None = None
    quantity: Decimal | None = None
    quantity_unit: str | None = None
    is_prn: bool
    created_at: datetime


class DispensableItem(BaseModel):
    model_config = ConfigDict(extra="forbid", from_attributes=True)
    item: PrescriptionItemsRead
    dispensed_quantity: Decimal
    remaining_quantity: Decimal


class PharmacyPrescription(BaseModel):
    model_config = ConfigDict(extra="forbid", from_attributes=True)
    prescription_id: UUID
    patient: PatientIdentity
    issuer: ProfessionalIdentity
    source: Literal["doctor"]
    status: Literal["active"]
    items: list[DispensableItem]


class ShareCreated(BaseModel):
    model_config = ConfigDict(extra="forbid", from_attributes=True)
    share: PrescriptionSharesRead
    claim_token: str
    claim_expires_at: datetime


class ShareDetail(BaseModel):
    model_config = ConfigDict(extra="forbid", from_attributes=True)
    share: PrescriptionSharesRead
    pharmacist: ProfessionalIdentity | None = None
    access_expires_at: datetime | None


class ShareDetailPage(BaseModel):
    model_config = ConfigDict(extra="forbid", from_attributes=True)
    items: list[ShareDetail]
    page: int
    page_size: int
    total: int


class ReasonInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    reason: str = Field(min_length=1, max_length=1000)
