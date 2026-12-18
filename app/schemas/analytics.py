from __future__ import annotations

from uuid import UUID

from pydantic import BaseModel, Field

from app.schemas.common import MoneyDecimal


class MonthlyAnalyticsQuery(BaseModel):
    year: int = Field(ge=1, le=9999, examples=[2026])
    month: int = Field(ge=1, le=12, examples=[11])


class MonthlyAnalyticsCategory(BaseModel):
    category_id: int
    category_name: str
    amount: MoneyDecimal
    expense_count: int
    percentage: MoneyDecimal


class MonthlyAnalyticsResponse(MonthlyAnalyticsQuery):
    group_id: UUID
    total_amount: MoneyDecimal
    total_expenses_count: int
    categories: list[MonthlyAnalyticsCategory]
