from __future__ import annotations

import uuid
from collections.abc import Sequence
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import TYPE_CHECKING, Annotated

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    WithJsonSchema,
    field_validator,
)

from app.core.enums import SplitType
from app.schemas.common import MoneyDecimal, PaginatedResponse, UTCDatetime

if TYPE_CHECKING:
    from app.models.expense import Expense, ExpenseSplit

MAX_MONEY_AMOUNT = Decimal("9999999999999.99")  # NUMERIC(15, 2)
TWO_DECIMAL_PLACES = Decimal("0.01")
ZERO_DECIMAL = Decimal("0.00")
HUNDRED_PERCENT = Decimal("100.00")


def _parse_strict_decimal(value: object, *, field_name: str) -> Decimal:
    """Chuyển đổi giá trị tài chính/phần trăm sang Decimal chuẩn 2 chữ số (cấm tuyệt đối float)."""
    if isinstance(value, bool) or isinstance(value, float):
        raise ValueError(
            f"Trường '{field_name}' phải truyền dưới dạng chuỗi số thập phân (ví dụ: '150000.00'), không dùng kiểu float."
        )
    if isinstance(value, Decimal):
        parsed = value
    elif isinstance(value, int):
        parsed = Decimal(value)
    elif isinstance(value, str):
        cleaned = value.strip()
        if not cleaned:
            raise ValueError(f"Trường '{field_name}' không được để trống.")
        try:
            parsed = Decimal(cleaned)
        except InvalidOperation as exc:
            raise ValueError(
                f"Trường '{field_name}' phải là số thập phân hợp lệ (ví dụ: '150000.00')."
            ) from exc
    else:
        raise ValueError(
            f"Trường '{field_name}' phải là chuỗi số thập phân hợp lệ."
        )

    if not parsed.is_finite():
        raise ValueError(f"Trường '{field_name}' phải là số thập phân hữu hạn.")

    quantized = parsed.quantize(TWO_DECIMAL_PLACES)
    if quantized != parsed:
        raise ValueError(
            f"Trường '{field_name}' chỉ được phép có tối đa 2 chữ số sau dấu phẩy."
        )
    if quantized == ZERO_DECIMAL:
        return ZERO_DECIMAL
    return quantized


def _validate_utc_expense_date(value: datetime) -> datetime:
    """Bắt buộc expense_date có thông tin múi giờ (ISO 8601) và chuẩn hóa về UTC."""
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(
            "Trường 'expense_date' phải tuân thủ chuẩn ISO 8601 có múi giờ UTC (ví dụ: '2026-11-18T19:30:00Z')."
        )
    return value.astimezone(timezone.utc)


MoneyInput = Annotated[
    Decimal,
    WithJsonSchema(
        {
            "type": "string",
            "example": "300000.00",
            "pattern": r"^\d+(\.\d{1,2})?$",
        }
    ),
]

PercentageInput = Annotated[
    Decimal,
    WithJsonSchema(
        {
            "type": "string",
            "example": "50.00",
            "pattern": r"^\d{1,3}(\.\d{1,2})?$",
        }
    ),
]


class ExpenseSplitItemRequest(BaseModel):
    """Phần tử chia tiền đầu vào cho từng thành viên trong khoản chi."""

    user_id: uuid.UUID
    amount: MoneyInput | None = None
    percentage: PercentageInput | None = None

    @field_validator("amount", mode="before")
    @classmethod
    def parse_amount(cls, value: object) -> Decimal | None:
        if value is None:
            return None
        parsed = _parse_strict_decimal(value, field_name="amount")
        if parsed < ZERO_DECIMAL:
            raise ValueError("Số tiền chia cho mỗi thành viên không được nhỏ hơn 0.00.")
        if parsed > MAX_MONEY_AMOUNT:
            raise ValueError("Số tiền vượt quá giới hạn lưu trữ NUMERIC(15, 2).")
        return parsed

    @field_validator("percentage", mode="before")
    @classmethod
    def parse_percentage(cls, value: object) -> Decimal | None:
        if value is None:
            return None
        parsed = _parse_strict_decimal(value, field_name="percentage")
        if parsed < ZERO_DECIMAL or parsed > HUNDRED_PERCENT:
            raise ValueError("Tỷ lệ phần trăm phải nằm trong khoảng từ 0.00 đến 100.00.")
        return parsed


class ExpenseCreateRequest(BaseModel):
    """Schema đầu vào cho API tạo khoản chi mới (POST /api/v1/groups/{group_id}/expenses)."""

    title: str = Field(..., min_length=1, max_length=255)
    total_amount: MoneyInput
    paid_by_user_id: uuid.UUID
    category_id: int = Field(..., gt=0)
    expense_date: UTCDatetime
    split_type: SplitType
    splits: list[ExpenseSplitItemRequest] = Field(..., min_length=1)

    @field_validator("title", mode="before")
    @classmethod
    def strip_title(cls, value: object) -> object:
        if isinstance(value, str):
            return value.strip()
        return value

    @field_validator("total_amount", mode="before")
    @classmethod
    def parse_total_amount(cls, value: object) -> Decimal:
        parsed = _parse_strict_decimal(value, field_name="total_amount")
        if parsed <= ZERO_DECIMAL:
            raise ValueError("Tổng số tiền khoản chi phải lớn hơn 0.00.")
        if parsed > MAX_MONEY_AMOUNT:
            raise ValueError("Tổng số tiền vượt quá giới hạn lưu trữ NUMERIC(15, 2).")
        return parsed

    @field_validator("expense_date", mode="after")
    @classmethod
    def ensure_utc_expense_date(cls, value: datetime) -> datetime:
        return _validate_utc_expense_date(value)


class ExpensePaidByResponse(BaseModel):
    """Thông tin rút gọn người trả tiền lồng trong phản hồi khoản chi."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    full_name: str


class ExpenseCategoryResponse(BaseModel):
    """Thông tin rút gọn danh mục chi tiêu lồng trong phản hồi khoản chi."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    name: str


class ExpenseSplitResponse(BaseModel):
    """Chi tiết phần chia tiền của từng thành viên kèm họ tên và số tiền chuỗi 2 chữ số thập phân."""

    user_id: uuid.UUID
    full_name: str
    amount: MoneyDecimal
    percentage: MoneyDecimal | None = None

    @classmethod
    def from_orm_split(cls, split: ExpenseSplit) -> ExpenseSplitResponse:
        """Ánh xạ từ ORM ExpenseSplit đã eager-load quan hệ user sang schema phản hồi."""
        return cls(
            user_id=split.user_id,
            full_name=split.user.full_name,
            amount=split.amount,
            percentage=split.percentage,
        )


class ExpenseResponse(BaseModel):
    """Schema phản hồi 201 Created / 200 OK cho một khoản chi tiêu đầy đủ thông tin lồng nhau."""

    id: uuid.UUID
    group_id: uuid.UUID
    title: str
    total_amount: MoneyDecimal
    split_type: SplitType
    paid_by: ExpensePaidByResponse
    category: ExpenseCategoryResponse
    splits: list[ExpenseSplitResponse]
    expense_date: UTCDatetime

    @classmethod
    def from_orm_expense(cls, expense: Expense) -> ExpenseResponse:
        """Ánh xạ từ ORM Expense đã eager-load (paid_by, category, splits.user) sang schema phản hồi."""
        return cls(
            id=expense.id,
            group_id=expense.group_id,
            title=expense.title,
            total_amount=expense.total_amount,
            split_type=SplitType(expense.split_type),
            paid_by=ExpensePaidByResponse.model_validate(expense.paid_by),
            category=ExpenseCategoryResponse.model_validate(expense.category),
            splits=[ExpenseSplitResponse.from_orm_split(s) for s in expense.splits],
            expense_date=expense.expense_date,
        )


class ExpenseListResponse(PaginatedResponse[ExpenseResponse]):
    """Schema phản hồi 200 OK cho danh sách khoản chi có phân trang (GET /api/v1/groups/{group_id}/expenses)."""

    @classmethod
    def from_orm_expenses(
        cls,
        expenses: Sequence[Expense],
        *,
        page: int,
        limit: int,
        total_items: int,
    ) -> ExpenseListResponse:
        """Ánh xạ danh sách ORM Expense đã eager-load cùng thông tin phân trang sang phản hồi chuẩn."""
        return cls.create(
            items=[ExpenseResponse.from_orm_expense(expense) for expense in expenses],
            page=page,
            limit=limit,
            total_items=total_items,
        )


__all__ = [
    "ExpenseCategoryResponse",
    "ExpenseCreateRequest",
    "ExpenseListResponse",
    "ExpensePaidByResponse",
    "ExpenseResponse",
    "ExpenseSplitItemRequest",
    "ExpenseSplitResponse",
]
