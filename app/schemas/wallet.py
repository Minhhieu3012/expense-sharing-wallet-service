from __future__ import annotations

import uuid
from typing import Literal

from pydantic import (
    AliasChoices,
    BaseModel,
    ConfigDict,
    Field,
)

from app.schemas.common import MoneyDecimal, PaginatedResponse, PositiveMoneyDecimal, UTCDatetime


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

    amount: PositiveMoneyDecimal
    reference_note: str | None = Field(default=None, max_length=255)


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
