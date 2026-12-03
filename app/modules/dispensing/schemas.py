"""ML-169 dispensing inputs and private, explicit history projections."""

from datetime import datetime
from decimal import Decimal
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_serializer, model_validator


class ContractModel(BaseModel):
    model_config = ConfigDict(extra="forbid", from_attributes=True)


class DispenseItemInput(ContractModel):
    prescription_item_id: UUID
    quantity: Annotated[Decimal, Field(gt=0, max_digits=12, decimal_places=3)]
    quantity_unit: Literal["tablet", "capsule", "mL"]

    @model_validator(mode="after")
    def whole_item_counts(self):
        if self.quantity_unit != "mL" and self.quantity != self.quantity.to_integral_value():
            raise ValueError("Tablet and capsule quantities must be whole item counts.")
        return self


class DispenseInput(ContractModel):
    share_id: UUID
    organization_id: UUID
    items: list[DispenseItemInput] = Field(min_length=1, max_length=100)
    notes: str | None = Field(default=None, max_length=1000)

    @model_validator(mode="after")
    def unique_items(self):
        ids = [item.prescription_item_id for item in self.items]
        if len(ids) != len(set(ids)):
            raise ValueError("Duplicate prescription item IDs are not allowed.")
        return self


class ReasonInput(ContractModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    reason: str = Field(min_length=1, max_length=1000)


class DispensingEventsRead(ContractModel):
    id: UUID
    prescription_id: UUID
    pharmacist_user_id: UUID
    organization_id: UUID
    share_id: UUID | None = None
    dispensed_at: datetime
    notes: str | None = None
    reversal_of_id: UUID | None = None
    reason: str | None = None
    created_at: datetime


class DispensingItemsRead(ContractModel):
    id: UUID
    event_id: UUID
    prescription_item_id: UUID
    quantity: Decimal
    quantity_unit: str

    @field_serializer("quantity", when_used="json")
    def numeric_quantity(self, value: Decimal) -> float:
        return float(value)


class DispenseDetail(ContractModel):
    event: DispensingEventsRead
    items: list[DispensingItemsRead]


class DispenseHistory(ContractModel):
    id: UUID
    prescription_reference: UUID
    organization_id: UUID
    dispensed_at: datetime
    reversal_of_id: UUID | None = None
    reason: str | None = None
    items: list[DispensingItemsRead]


class DispenseDetailPage(ContractModel):
    items: list[DispenseDetail]
    page: int
    page_size: int
    total: int


class DispenseHistoryPage(ContractModel):
    items: list[DispenseHistory]
    page: int
    page_size: int
    total: int
