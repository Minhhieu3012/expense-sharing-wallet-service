from __future__ import annotations

from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from app.schemas.common import MoneyDecimal, PositiveMoneyDecimal, UTCDatetime


class SettlementRequest(BaseModel):
    """Dữ liệu do người trả tiền gửi để yêu cầu thanh toán công nợ."""

    model_config = ConfigDict(extra="forbid")

    payee_id: UUID
    amount: PositiveMoneyDecimal
    note: str | None = Field(default=None, max_length=255)


class SettlementResponse(BaseModel):
    """Kết quả thanh toán theo hợp đồng API của nhóm."""

    settlement_id: UUID
    group_id: UUID
    payer_user_id: UUID
    payee_user_id: UUID
    amount: MoneyDecimal
    sender_new_balance: MoneyDecimal
    settled_at: UTCDatetime
