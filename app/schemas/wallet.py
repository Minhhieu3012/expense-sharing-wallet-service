from __future__ import annotations

import uuid
from decimal import Decimal
from typing import Annotated, Literal

from pydantic import (
    AliasChoices,
    BaseModel,
    ConfigDict,
    Field,
    WithJsonSchema,
    field_validator,
)

from app.schemas.common import MoneyDecimal, PaginatedResponse, UTCDatetime


LedgerTransactionType = Literal["DEPOSIT", "SETTLEMENT_OUT", "SETTLEMENT_IN"]


class WalletResponse(BaseModel):
    """Thông tin ví cá nhân."""

    model_config = ConfigDict(from_attributes=True)

    wallet_id: uuid.UUID = Field(validation_alias=AliasChoices("wallet_id", "id"))
    user_id: uuid.UUID
    balance: MoneyDecimal
    currency: str
    updated_at: UTCDatetime


class WalletTopUpRequest(BaseModel):
    """Yêu cầu nạp tiền giả lập vào ví cá nhân."""

    amount: Annotated[
        MoneyDecimal,
        WithJsonSchema(
            {
                "type": "string",
                "example": "500000.00",
                "pattern": r"^(?!0+\.00$)\d{1,13}\.\d{2}$",
            },
            mode="validation",
        ),
    ] = Field(gt=Decimal("0.00"), max_digits=15, decimal_places=2)
    reference_note: str | None = Field(default=None, max_length=255)

    @field_validator("amount", mode="before")
    @classmethod
    def reject_float_amount(cls, value: object) -> object:
        if isinstance(value, float):
            raise ValueError("Số tiền nạp phải được truyền dưới dạng chuỗi thập phân.")
        return value

    @field_validator("amount")
    @classmethod
    def validate_amount_decimal_places(cls, value: Decimal) -> Decimal:
        if value.as_tuple().exponent < -2:
            raise ValueError("Số tiền nạp chỉ được có tối đa 2 chữ số thập phân.")
        return value


class WalletTopUpResponse(WalletResponse):
    """Thông tin ví sau khi nạp tiền kèm mã giao dịch sổ cái."""

    ledger_entry_id: uuid.UUID


class LedgerEntryResponse(BaseModel):
    """Một bản ghi biến động số dư ví."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    wallet_id: uuid.UUID
    transaction_type: LedgerTransactionType
    amount: MoneyDecimal
    balance_before: MoneyDecimal
    balance_after: MoneyDecimal
    reference_id: uuid.UUID | None = None
    reference_note: str | None = None
    created_at: UTCDatetime


class LedgerListResponse(PaginatedResponse[LedgerEntryResponse]):
    """Lịch sử giao dịch sổ cái kèm metadata phân trang."""


__all__ = [
    "LedgerEntryResponse",
    "LedgerListResponse",
    "LedgerTransactionType",
    "WalletResponse",
    "WalletTopUpRequest",
    "WalletTopUpResponse",
]
