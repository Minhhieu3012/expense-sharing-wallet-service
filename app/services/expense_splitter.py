from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from decimal import ROUND_DOWN, Decimal
from enum import StrEnum

from app.core.exceptions import BadRequestException

TWO_DECIMAL_PLACES = Decimal("0.01")
ZERO_AMOUNT = Decimal("0.00")
HUNDRED_PERCENT = Decimal("100.00")


class SplitType(StrEnum):
    """3 chế độ chia tiền của hệ thống (khớp chk_expenses_split_type)."""

    EQUAL = "EQUAL"
    EXACT = "EXACT"
    PERCENTAGE = "PERCENTAGE"


@dataclass(frozen=True, slots=True)
class SplitInput:
    """Dữ liệu đầu vào thuần túy cho từng thành viên tham gia chia khoản chi."""

    user_id: uuid.UUID
    amount: Decimal | None = None
    percentage: Decimal | None = None


@dataclass(frozen=True, slots=True)
class CalculatedSplit:
    """Kết quả chia tiền chuẩn hóa với độ chính xác cố định 2 chữ số thập phân."""

    user_id: uuid.UUID
    amount: Decimal
    percentage: Decimal | None = None


def _ensure_exact_decimal(value: object, *, field_name: str) -> Decimal:
    """Ép buộc kiểu Decimal thuần (tuyệt đối cấm float) và kiểm tra tối đa 2 chữ số thập phân."""
    if isinstance(value, float):
        raise TypeError(
            f"Trường '{field_name}' tuyệt đối không được dùng kiểu float; hãy truyền decimal.Decimal."
        )
    if not isinstance(value, Decimal):
        raise TypeError(
            f"Trường '{field_name}' phải có kiểu decimal.Decimal, nhận được {type(value).__name__}."
        )
    if not value.is_finite():
        raise BadRequestException(
            message=f"Giá trị '{field_name}' phải là số thập phân hữu hạn.",
            code="INVALID_DECIMAL_VALUE",
            details={"field": field_name},
        )

    quantized = value.quantize(TWO_DECIMAL_PLACES)
    if quantized != value:
        raise BadRequestException(
            message=f"Giá trị '{field_name}' chỉ được phép có tối đa 2 chữ số sau dấu phẩy.",
            code="INVALID_DECIMAL_PRECISION",
            details={"field": field_name, "value": str(value)},
        )
    if quantized == ZERO_AMOUNT:
        return ZERO_AMOUNT
    return quantized


def _validate_total_amount(total_amount: Decimal) -> Decimal:
    normalized = _ensure_exact_decimal(total_amount, field_name="total_amount")
    if normalized <= ZERO_AMOUNT:
        raise BadRequestException(
            message="Tổng số tiền khoản chi phải lớn hơn 0.00.",
            code="INVALID_TOTAL_AMOUNT",
            details={"total_amount": str(normalized)},
        )
    return normalized


def _validate_unique_participants(user_ids: Sequence[uuid.UUID]) -> None:
    if not user_ids:
        raise BadRequestException(
            message="Danh sách thành viên tham gia chia tiền không được để trống.",
            code="EMPTY_SPLITS",
        )

    seen: set[uuid.UUID] = set()
    duplicates: list[str] = []
    for uid in user_ids:
        if uid in seen:
            duplicates.append(str(uid))
        seen.add(uid)

    if duplicates:
        raise BadRequestException(
            message="Danh sách chia tiền không được chứa thành viên bị trùng lặp.",
            code="DUPLICATE_SPLIT_PARTICIPANTS",
            details={"duplicate_user_ids": duplicates},
        )


def _select_remainder_recipient_index(
    user_ids: Sequence[uuid.UUID],
    created_by_user_id: uuid.UUID,
) -> int:
    """BR-02: Cộng phần chênh lệch số lẻ cho người tạo khoản chi (fallback về phần tử đầu nếu người tạo không tham gia)."""
    for idx, uid in enumerate(user_ids):
        if uid == created_by_user_id:
            return idx
    return 0


def calculate_equal_splits(
    total_amount: Decimal,
    participant_ids: Sequence[uuid.UUID],
    created_by_user_id: uuid.UUID,
) -> list[CalculatedSplit]:
    """Chia đều tổng số tiền (EQUAL) và dồn phần dư lẻ cho người tạo khoản chi (BR-02)."""
    normalized_total = _validate_total_amount(total_amount)
    _validate_unique_participants(participant_ids)

    count = Decimal(len(participant_ids))
    base_share = (normalized_total / count).quantize(
        TWO_DECIMAL_PLACES,
        rounding=ROUND_DOWN,
    )
    remainder = (normalized_total - (base_share * count)).quantize(TWO_DECIMAL_PLACES)

    recipient_idx = _select_remainder_recipient_index(
        participant_ids,
        created_by_user_id,
    )

    results: list[CalculatedSplit] = []
    for idx, uid in enumerate(participant_ids):
        share = base_share + remainder if idx == recipient_idx else base_share
        results.append(
            CalculatedSplit(
                user_id=uid,
                amount=share.quantize(TWO_DECIMAL_PLACES),
                percentage=None,
            )
        )
    return results


def calculate_exact_splits(
    total_amount: Decimal,
    splits: Sequence[SplitInput],
) -> list[CalculatedSplit]:
    """Chia theo số tiền cụ thể (EXACT) và kiểm tra tổng phải khớp chính xác total_amount (BR-03)."""
    normalized_total = _validate_total_amount(total_amount)
    _validate_unique_participants([item.user_id for item in splits])

    calculated: list[CalculatedSplit] = []
    running_sum = ZERO_AMOUNT

    for item in splits:
        if item.amount is None:
            raise BadRequestException(
                message="Chế độ chia EXACT bắt buộc truyền số tiền cho từng thành viên.",
                code="MISSING_SPLIT_AMOUNT",
                details={"user_id": str(item.user_id)},
            )
        normalized_amount = _ensure_exact_decimal(item.amount, field_name="amount")
        if normalized_amount < ZERO_AMOUNT:
            raise BadRequestException(
                message="Số tiền chia cho mỗi thành viên không được nhỏ hơn 0.00.",
                code="NEGATIVE_SPLIT_AMOUNT",
                details={
                    "user_id": str(item.user_id),
                    "amount": str(normalized_amount),
                },
            )
        running_sum += normalized_amount
        calculated.append(
            CalculatedSplit(
                user_id=item.user_id,
                amount=normalized_amount,
                percentage=None,
            )
        )

    if running_sum != normalized_total:
        raise BadRequestException(
            message="Tổng số tiền chia chi tiết phải bằng chính xác tổng giá trị khoản chi.",
            code="INVALID_EXACT_SPLIT_TOTAL",
            details={
                "total_amount": str(normalized_total),
                "splits_sum": str(running_sum),
                "difference": str(normalized_total - running_sum),
            },
        )

    return calculated


def calculate_percentage_splits(
    total_amount: Decimal,
    splits: Sequence[SplitInput],
    created_by_user_id: uuid.UUID,
) -> list[CalculatedSplit]:
    """Chia theo tỷ lệ phần trăm (PERCENTAGE), tổng bắt buộc đúng 100.00% (BR-03) và dồn lẻ theo BR-02."""
    normalized_total = _validate_total_amount(total_amount)
    user_ids = [item.user_id for item in splits]
    _validate_unique_participants(user_ids)

    normalized_percentages: list[Decimal] = []
    total_percentage = ZERO_AMOUNT

    for item in splits:
        if item.percentage is None:
            raise BadRequestException(
                message="Chế độ chia PERCENTAGE bắt buộc truyền tỷ lệ phần trăm cho từng thành viên.",
                code="MISSING_SPLIT_PERCENTAGE",
                details={"user_id": str(item.user_id)},
            )
        pct = _ensure_exact_decimal(item.percentage, field_name="percentage")
        if pct < ZERO_AMOUNT or pct > HUNDRED_PERCENT:
            raise BadRequestException(
                message="Tỷ lệ phần trăm phải nằm trong khoảng từ 0.00 đến 100.00.",
                code="INVALID_SPLIT_PERCENTAGE_RANGE",
                details={
                    "user_id": str(item.user_id),
                    "percentage": str(pct),
                },
            )
        normalized_percentages.append(pct)
        total_percentage += pct

    if total_percentage != HUNDRED_PERCENT:
        raise BadRequestException(
            message="Tổng tỷ lệ phần trăm của tất cả thành viên tham gia phải bằng đúng 100.00%.",
            code="INVALID_PERCENTAGE_SPLIT_TOTAL",
            details={
                "expected_percentage": str(HUNDRED_PERCENT),
                "actual_percentage": str(total_percentage),
            },
        )

    # Làm tròn xuống từng phần chia để phần dư luôn >= 0.00 (tránh phát sinh số tiền âm)
    # rồi cộng phần dư cho người tạo khoản chi (BR-02).
    raw_amounts: list[Decimal] = []
    allocated_sum = ZERO_AMOUNT
    for pct in normalized_percentages:
        share = ((normalized_total * pct) / HUNDRED_PERCENT).quantize(
            TWO_DECIMAL_PLACES,
            rounding=ROUND_DOWN,
        )
        raw_amounts.append(share)
        allocated_sum += share

    remainder = (normalized_total - allocated_sum).quantize(TWO_DECIMAL_PLACES)
    recipient_idx = _select_remainder_recipient_index(user_ids, created_by_user_id)

    results: list[CalculatedSplit] = []
    for idx, (uid, pct, share) in enumerate(
        zip(user_ids, normalized_percentages, raw_amounts, strict=True)
    ):
        final_amount = share + remainder if idx == recipient_idx else share
        results.append(
            CalculatedSplit(
                user_id=uid,
                amount=final_amount.quantize(TWO_DECIMAL_PLACES),
                percentage=pct,
            )
        )
    return results


def calculate_expense_splits(
    *,
    total_amount: Decimal,
    split_type: SplitType | str,
    splits: Sequence[SplitInput],
    created_by_user_id: uuid.UUID,
) -> list[CalculatedSplit]:
    """Hàm điều phối tính toán chia tiền thống nhất cho cả 3 chế độ EQUAL, EXACT, PERCENTAGE."""
    try:
        resolved_type = SplitType(split_type)
    except ValueError as exc:
        raise BadRequestException(
            message="Chế độ chia tiền không hợp lệ. Chỉ hỗ trợ EQUAL, EXACT hoặc PERCENTAGE.",
            code="INVALID_SPLIT_TYPE",
            details={"split_type": str(split_type)},
        ) from exc

    if resolved_type is SplitType.EQUAL:
        return calculate_equal_splits(
            total_amount=total_amount,
            participant_ids=[item.user_id for item in splits],
            created_by_user_id=created_by_user_id,
        )
    if resolved_type is SplitType.EXACT:
        return calculate_exact_splits(
            total_amount=total_amount,
            splits=splits,
        )
    return calculate_percentage_splits(
        total_amount=total_amount,
        splits=splits,
        created_by_user_id=created_by_user_id,
    )


__all__ = [
    "CalculatedSplit",
    "HUNDRED_PERCENT",
    "SplitInput",
    "SplitType",
    "TWO_DECIMAL_PLACES",
    "ZERO_AMOUNT",
    "calculate_equal_splits",
    "calculate_exact_splits",
    "calculate_expense_splits",
    "calculate_percentage_splits",
]
