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
class ValidatedSplitInputs:
    """Dữ liệu đầu vào đã qua lớp kiểm tra chung và chuẩn hóa 2 chữ số thập phân."""

    total_amount: Decimal
    splits: tuple[SplitInput, ...]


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


def validate_split_inputs(
    *,
    total_amount: Decimal,
    splits: Sequence[SplitInput],
) -> ValidatedSplitInputs:
    """Lớp kiểm tra dữ liệu đầu vào chung cho cả 3 chế độ EQUAL, EXACT và PERCENTAGE.

    Ràng buộc thống nhất (ném AppException / BadRequestException 400 ngay khi vi phạm):
    - total_amount > 0.00 (Decimal tối đa 2 chữ số thập phân).
    - Danh sách người chia không rỗng và không trùng lặp user_id.
    - Số tiền từng phần (nếu truyền) không âm (>= 0.00).
    - Tỷ lệ phần trăm từng phần (nếu truyền) nằm trong [0.00, 100.00].
    """
    normalized_total = _ensure_exact_decimal(total_amount, field_name="total_amount")
    if normalized_total <= ZERO_AMOUNT:
        raise BadRequestException(
            message="Tổng số tiền khoản chi phải lớn hơn 0.00.",
            code="INVALID_TOTAL_AMOUNT",
            details={"total_amount": str(normalized_total)},
        )

    if not splits:
        raise BadRequestException(
            message="Danh sách thành viên tham gia chia tiền không được để trống.",
            code="EMPTY_SPLITS",
        )

    seen_user_ids: set[uuid.UUID] = set()
    duplicate_user_ids: list[str] = []
    normalized_splits: list[SplitInput] = []

    for item in splits:
        if item.user_id in seen_user_ids:
            duplicate_user_ids.append(str(item.user_id))
        seen_user_ids.add(item.user_id)

        normalized_amount: Decimal | None = None
        if item.amount is not None:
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

        normalized_percentage: Decimal | None = None
        if item.percentage is not None:
            normalized_percentage = _ensure_exact_decimal(
                item.percentage,
                field_name="percentage",
            )
            if (
                normalized_percentage < ZERO_AMOUNT
                or normalized_percentage > HUNDRED_PERCENT
            ):
                raise BadRequestException(
                    message="Tỷ lệ phần trăm phải nằm trong khoảng từ 0.00 đến 100.00.",
                    code="INVALID_SPLIT_PERCENTAGE_RANGE",
                    details={
                        "user_id": str(item.user_id),
                        "percentage": str(normalized_percentage),
                    },
                )

        normalized_splits.append(
            SplitInput(
                user_id=item.user_id,
                amount=normalized_amount,
                percentage=normalized_percentage,
            )
        )

    if duplicate_user_ids:
        raise BadRequestException(
            message="Danh sách chia tiền không được chứa thành viên bị trùng lặp.",
            code="DUPLICATE_SPLIT_PARTICIPANTS",
            details={"duplicate_user_ids": duplicate_user_ids},
        )

    return ValidatedSplitInputs(
        total_amount=normalized_total,
        splits=tuple(normalized_splits),
    )


def _select_remainder_recipient_index(
    user_ids: Sequence[uuid.UUID],
    created_by_user_id: uuid.UUID,
    paid_by_user_id: uuid.UUID | None = None,
) -> int:
    """BR-02: Chọn người nhận phần dư lẻ theo thứ tự ưu tiên tất định:

    1. Người tạo khoản chi (created_by_user_id) nếu có mặt trong danh sách chia.
    2. Người trả tiền (paid_by_user_id) nếu được truyền và có mặt trong danh sách chia.
    3. Người đầu tiên theo thứ tự sắp xếp cố định user_id (không phụ thuộc thứ tự mảng đầu vào).
    """
    for idx, uid in enumerate(user_ids):
        if uid == created_by_user_id:
            return idx
    if paid_by_user_id is not None:
        for idx, uid in enumerate(user_ids):
            if uid == paid_by_user_id:
                return idx
    return min(range(len(user_ids)), key=lambda i: user_ids[i])


def _calculate_equal_validated(
    validated: ValidatedSplitInputs,
    created_by_user_id: uuid.UUID,
    paid_by_user_id: uuid.UUID | None = None,
) -> list[CalculatedSplit]:
    user_ids = [item.user_id for item in validated.splits]
    # Quy đổi chính xác sang đơn vị 0.01 (số nguyên) rồi dùng divmod để tránh hoàn toàn
    # sai số độ chính xác ngữ cảnh (Decimal context precision) với mọi giá trị NUMERIC(15, 2).
    total_units = int((validated.total_amount / TWO_DECIMAL_PLACES).to_integral_exact())
    base_units, remainder_units = divmod(total_units, len(user_ids))

    base_share = (Decimal(base_units) * TWO_DECIMAL_PLACES).quantize(TWO_DECIMAL_PLACES)
    remainder = (Decimal(remainder_units) * TWO_DECIMAL_PLACES).quantize(
        TWO_DECIMAL_PLACES
    )

    recipient_idx = _select_remainder_recipient_index(
        user_ids,
        created_by_user_id,
        paid_by_user_id,
    )

    results: list[CalculatedSplit] = []
    for idx, uid in enumerate(user_ids):
        share = base_share + remainder if idx == recipient_idx else base_share
        results.append(
            CalculatedSplit(
                user_id=uid,
                amount=share.quantize(TWO_DECIMAL_PLACES),
                percentage=None,
            )
        )
    return results


def _calculate_exact_validated(
    validated: ValidatedSplitInputs,
) -> list[CalculatedSplit]:
    calculated: list[CalculatedSplit] = []
    running_sum = ZERO_AMOUNT

    for item in validated.splits:
        if item.amount is None:
            raise BadRequestException(
                message="Chế độ chia EXACT bắt buộc truyền số tiền cho từng thành viên.",
                code="MISSING_SPLIT_AMOUNT",
                details={"user_id": str(item.user_id)},
            )
        running_sum += item.amount
        calculated.append(
            CalculatedSplit(
                user_id=item.user_id,
                amount=item.amount,
                percentage=None,
            )
        )

    if running_sum != validated.total_amount:
        raise BadRequestException(
            message="Tổng số tiền chia chi tiết phải bằng chính xác tổng giá trị khoản chi.",
            code="INVALID_EXACT_SPLIT_TOTAL",
            details={
                "total_amount": str(validated.total_amount),
                "splits_sum": str(running_sum),
                "difference": str(validated.total_amount - running_sum),
            },
        )

    return calculated


def _calculate_percentage_validated(
    validated: ValidatedSplitInputs,
    created_by_user_id: uuid.UUID,
    paid_by_user_id: uuid.UUID | None = None,
) -> list[CalculatedSplit]:
    user_ids: list[uuid.UUID] = []
    normalized_percentages: list[Decimal] = []
    total_percentage = ZERO_AMOUNT

    for item in validated.splits:
        if item.percentage is None:
            raise BadRequestException(
                message="Chế độ chia PERCENTAGE bắt buộc truyền tỷ lệ phần trăm cho từng thành viên.",
                code="MISSING_SPLIT_PERCENTAGE",
                details={"user_id": str(item.user_id)},
            )
        user_ids.append(item.user_id)
        normalized_percentages.append(item.percentage)
        total_percentage += item.percentage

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
    # rồi cộng phần dư theo cùng quy tắc BR-02 như chế độ EQUAL.
    raw_amounts: list[Decimal] = []
    allocated_sum = ZERO_AMOUNT
    for pct in normalized_percentages:
        share = ((validated.total_amount * pct) / HUNDRED_PERCENT).quantize(
            TWO_DECIMAL_PLACES,
            rounding=ROUND_DOWN,
        )
        raw_amounts.append(share)
        allocated_sum += share

    remainder = (validated.total_amount - allocated_sum).quantize(TWO_DECIMAL_PLACES)
    recipient_idx = _select_remainder_recipient_index(
        user_ids,
        created_by_user_id,
        paid_by_user_id,
    )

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


def calculate_equal_splits(
    total_amount: Decimal,
    participant_ids: Sequence[uuid.UUID],
    created_by_user_id: uuid.UUID,
    *,
    paid_by_user_id: uuid.UUID | None = None,
) -> list[CalculatedSplit]:
    """Chia đều tổng số tiền (EQUAL) và dồn phần dư lẻ theo BR-02 (creator -> payer -> min user_id)."""
    validated = validate_split_inputs(
        total_amount=total_amount,
        splits=[SplitInput(user_id=uid) for uid in participant_ids],
    )
    return _calculate_equal_validated(
        validated,
        created_by_user_id,
        paid_by_user_id,
    )


def calculate_exact_splits(
    total_amount: Decimal,
    splits: Sequence[SplitInput],
) -> list[CalculatedSplit]:
    """Chia theo số tiền cụ thể (EXACT) và kiểm tra tổng phải khớp chính xác total_amount (BR-03)."""
    validated = validate_split_inputs(total_amount=total_amount, splits=splits)
    return _calculate_exact_validated(validated)


def calculate_percentage_splits(
    total_amount: Decimal,
    splits: Sequence[SplitInput],
    created_by_user_id: uuid.UUID,
    *,
    paid_by_user_id: uuid.UUID | None = None,
) -> list[CalculatedSplit]:
    """Chia theo tỷ lệ phần trăm (PERCENTAGE), tổng bắt buộc đúng 100.00% (BR-03) và bù dư theo BR-02."""
    validated = validate_split_inputs(total_amount=total_amount, splits=splits)
    return _calculate_percentage_validated(
        validated,
        created_by_user_id,
        paid_by_user_id,
    )


def calculate_expense_splits(
    *,
    total_amount: Decimal,
    split_type: SplitType | str,
    splits: Sequence[SplitInput],
    created_by_user_id: uuid.UUID,
    paid_by_user_id: uuid.UUID | None = None,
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

    # Chạy lớp kiểm tra đầu vào chung trước khi điều phối sang từng chế độ chia.
    validated = validate_split_inputs(total_amount=total_amount, splits=splits)

    if resolved_type is SplitType.EQUAL:
        return _calculate_equal_validated(
            validated,
            created_by_user_id,
            paid_by_user_id,
        )
    if resolved_type is SplitType.EXACT:
        return _calculate_exact_validated(validated)
    return _calculate_percentage_validated(
        validated,
        created_by_user_id,
        paid_by_user_id,
    )


__all__ = [
    "CalculatedSplit",
    "HUNDRED_PERCENT",
    "SplitInput",
    "SplitType",
    "TWO_DECIMAL_PLACES",
    "ValidatedSplitInputs",
    "ZERO_AMOUNT",
    "calculate_equal_splits",
    "calculate_exact_splits",
    "calculate_expense_splits",
    "calculate_percentage_splits",
    "validate_split_inputs",
]
