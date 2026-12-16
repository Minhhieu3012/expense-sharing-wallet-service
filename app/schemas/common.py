from __future__ import annotations

from datetime import datetime, timezone
from decimal import ROUND_HALF_UP, Decimal
from typing import Annotated, Generic, Self, TypeVar

from pydantic import (
    AfterValidator,
    BaseModel,
    BeforeValidator,
    EmailStr,
    Field,
    PlainSerializer,
    WithJsonSchema,
)

TWO_DECIMAL_PLACES = Decimal("0.01")
DEFAULT_PAGE = 1
DEFAULT_LIMIT = 20
MAX_LIMIT = 100

ItemT = TypeVar("ItemT")


def strip_email_whitespace(value: object) -> object:
    """Cắt khoảng trắng hai đầu trước khi EmailStr kiểm tra định dạng."""
    if isinstance(value, str):
        return value.strip()
    return value


def normalize_email(value: EmailStr) -> str:
    """Chuẩn hóa email về chữ thường và kiểm tra giới hạn độ dài cột DB."""
    normalized = str(value).strip().lower()
    if len(normalized) > 255:
        raise ValueError("Email không được vượt quá 255 ký tự.")
    return normalized


def format_money(value: Decimal) -> str:
    """Định dạng Decimal thành chuỗi số thập phân cố định 2 chữ số sau dấu phẩy (ví dụ: '0.00')."""
    quantized = value.quantize(TWO_DECIMAL_PLACES, rounding=ROUND_HALF_UP)
    if quantized == Decimal("0.00"):
        quantized = Decimal("0.00")
    return str(quantized)


def format_utc_datetime(value: datetime) -> str:
    """Chuyển đổi datetime sang chuỗi chuẩn ISO 8601 ở múi giờ UTC (hậu tố 'Z')."""
    if value.tzinfo is None:
        utc_value = value.replace(tzinfo=timezone.utc)
    else:
        utc_value = value.astimezone(timezone.utc)
    return utc_value.isoformat().replace("+00:00", "Z")


MoneyDecimal = Annotated[
    Decimal,
    PlainSerializer(format_money, return_type=str, when_used="json"),
    WithJsonSchema(
        {
            "type": "string",
            "example": "0.00",
            "pattern": r"^-?\d+\.\d{2}$",
        }
    ),
]


def _reject_float_amount(value: object) -> object:
    if isinstance(value, float):
        raise ValueError("Số tiền phải được truyền dưới dạng chuỗi thập phân.")
    return value


def _validate_amount_decimal_places(value: Decimal) -> Decimal:
    if value.as_tuple().exponent < -2:
        raise ValueError("Số tiền chỉ được có tối đa 2 chữ số thập phân.")
    return value


PositiveMoneyDecimal = Annotated[
    MoneyDecimal,
    Field(gt=Decimal("0.00"), max_digits=15, decimal_places=2),
    BeforeValidator(_reject_float_amount),
    AfterValidator(_validate_amount_decimal_places),
    WithJsonSchema(
        {
            "type": "string",
            "example": "500000.00",
            "pattern": r"^(?!0+\.00$)\d{1,13}\.\d{2}$",
        },
        mode="validation",
    ),
]

UTCDatetime = Annotated[
    datetime,
    PlainSerializer(format_utc_datetime, return_type=str, when_used="json"),
    WithJsonSchema(
        {
            "type": "string",
            "format": "date-time",
            "example": "2026-11-18T10:00:00Z",
        }
    ),
]


class PaginationMeta(BaseModel):
    """Metadata phân trang thống nhất theo hợp đồng API (mục 1 - Pagination)."""

    page: int = Field(..., ge=1, examples=[1])
    limit: int = Field(..., ge=1, le=MAX_LIMIT, examples=[20])
    total_items: int = Field(..., ge=0, examples=[250])
    total_pages: int = Field(..., ge=0, examples=[13])

    @classmethod
    def build(
        cls,
        *,
        page: int,
        limit: int,
        total_items: int,
    ) -> PaginationMeta:
        """Khởi tạo PaginationMeta và tự động tính total_pages bằng phép chia trần số nguyên."""
        total_pages = (
            (total_items + limit - 1) // limit
            if total_items > 0 and limit > 0
            else 0
        )
        return cls(
            page=page,
            limit=limit,
            total_items=total_items,
            total_pages=total_pages,
        )


class PaginatedResponse(BaseModel, Generic[ItemT]):
    """Schema bao bọc phản hồi danh sách phân trang dùng chung: {'items': [...], 'meta': {...}}."""

    items: list[ItemT]
    meta: PaginationMeta

    @classmethod
    def create(
        cls,
        *,
        items: list[ItemT],
        page: int,
        limit: int,
        total_items: int,
    ) -> Self:
        """Khởi tạo phản hồi phân trang kèm tự động tính toán metadata phân trang."""
        return cls(
            items=items,
            meta=PaginationMeta.build(
                page=page,
                limit=limit,
                total_items=total_items,
            ),
        )


__all__ = [
    "DEFAULT_LIMIT",
    "DEFAULT_PAGE",
    "MAX_LIMIT",
    "MoneyDecimal",
    "PaginatedResponse",
    "PaginationMeta",
    "PositiveMoneyDecimal",
    "UTCDatetime",
    "format_money",
    "format_utc_datetime",
    "normalize_email",
    "strip_email_whitespace",
]
