import ast
import inspect
import uuid
from decimal import Decimal

import pytest

from app.core.exceptions import BadRequestException
from app.services import expense_splitter
from app.services.expense_splitter import (
    CalculatedSplit,
    SplitInput,
    SplitType,
    calculate_equal_splits,
    calculate_exact_splits,
    calculate_expense_splits,
    calculate_percentage_splits,
)


def test_expense_splitter_module_is_pure_without_orm_db_or_redis_imports() -> None:
    """Đảm bảo module tách biệt hoàn toàn khỏi ORM, SQLAlchemy, PostgreSQL và Redis."""
    source = inspect.getsource(expense_splitter)
    tree = ast.parse(source)

    imported_modules: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported_modules.add(alias.name)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported_modules.add(node.module)

    forbidden_prefixes = (
        "sqlalchemy",
        "psycopg2",
        "redis",
        "fastapi",
        "app.models",
        "app.core.database",
        "app.core.redis",
    )
    for mod in imported_modules:
        assert not mod.startswith(forbidden_prefixes), f"Import không hợp lệ: {mod}"


# ============================================================================
# EQUAL + BR-02 (DỒN SỐ LẺ CHO NGƯỜI TẠO KHOẢN CHI)
# ============================================================================


def test_equal_split_divisible_amount() -> None:
    u1, u2, u3 = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()

    result = calculate_expense_splits(
        total_amount=Decimal("300000.00"),
        split_type=SplitType.EQUAL,
        splits=[SplitInput(u1), SplitInput(u2), SplitInput(u3)],
        created_by_user_id=u1,
    )

    assert result == [
        CalculatedSplit(user_id=u1, amount=Decimal("100000.00"), percentage=None),
        CalculatedSplit(user_id=u2, amount=Decimal("100000.00"), percentage=None),
        CalculatedSplit(user_id=u3, amount=Decimal("100000.00"), percentage=None),
    ]
    assert sum((s.amount for s in result), Decimal("0.00")) == Decimal("300000.00")


def test_equal_split_assigns_remainder_to_creator_per_br02() -> None:
    # 100.000,00 / 3 = 33.333,33 dư 0,01 -> cộng dồn cho người tạo (u2, không nằm ở vị trí đầu)
    u1, u2, u3 = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()

    result = calculate_equal_splits(
        total_amount=Decimal("100000.00"),
        participant_ids=[u1, u2, u3],
        created_by_user_id=u2,
    )

    assert result == [
        CalculatedSplit(user_id=u1, amount=Decimal("33333.33"), percentage=None),
        CalculatedSplit(user_id=u2, amount=Decimal("33333.34"), percentage=None),
        CalculatedSplit(user_id=u3, amount=Decimal("33333.33"), percentage=None),
    ]
    assert sum((s.amount for s in result), Decimal("0.00")) == Decimal("100000.00")


def test_equal_split_two_cent_remainder_and_creator_not_in_participants() -> None:
    # 200.00 / 3 = 66.66 dư 0.02; người tạo (creator) không nằm trong danh sách chia -> dồn về người đầu tiên
    u1, u2, u3, creator = uuid.uuid4(), uuid.uuid4(), uuid.uuid4(), uuid.uuid4()

    result = calculate_equal_splits(
        total_amount=Decimal("200.00"),
        participant_ids=[u1, u2, u3],
        created_by_user_id=creator,
    )

    assert result == [
        CalculatedSplit(user_id=u1, amount=Decimal("66.68"), percentage=None),
        CalculatedSplit(user_id=u2, amount=Decimal("66.66"), percentage=None),
        CalculatedSplit(user_id=u3, amount=Decimal("66.66"), percentage=None),
    ]
    assert sum((s.amount for s in result), Decimal("0.00")) == Decimal("200.00")


def test_equal_split_tiny_one_cent_bill_keeps_all_shares_non_negative() -> None:
    u1, u2, u3 = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()

    result = calculate_equal_splits(
        total_amount=Decimal("0.01"),
        participant_ids=[u1, u2, u3],
        created_by_user_id=u3,
    )

    assert result == [
        CalculatedSplit(user_id=u1, amount=Decimal("0.00"), percentage=None),
        CalculatedSplit(user_id=u2, amount=Decimal("0.00"), percentage=None),
        CalculatedSplit(user_id=u3, amount=Decimal("0.01"), percentage=None),
    ]
    assert all(s.amount >= Decimal("0.00") for s in result)


# ============================================================================
# EXACT + BR-03
# ============================================================================


def test_exact_split_succeeds_when_sum_matches_total_amount() -> None:
    u1, u2 = uuid.uuid4(), uuid.uuid4()

    result = calculate_expense_splits(
        total_amount=Decimal("200000.00"),
        split_type="EXACT",
        splits=[
            SplitInput(user_id=u1, amount=Decimal("120000.00")),
            SplitInput(user_id=u2, amount=Decimal("80000.00")),
        ],
        created_by_user_id=u1,
    )

    assert result == [
        CalculatedSplit(user_id=u1, amount=Decimal("120000.00"), percentage=None),
        CalculatedSplit(user_id=u2, amount=Decimal("80000.00"), percentage=None),
    ]


def test_exact_split_rejects_mismatched_sum_negative_or_missing_amount() -> None:
    u1, u2 = uuid.uuid4(), uuid.uuid4()

    # Tổng chia lệch 0.01 -> 400 INVALID_EXACT_SPLIT_TOTAL
    with pytest.raises(BadRequestException) as exc_sum:
        calculate_exact_splits(
            total_amount=Decimal("100.00"),
            splits=[
                SplitInput(user_id=u1, amount=Decimal("50.00")),
                SplitInput(user_id=u2, amount=Decimal("49.99")),
            ],
        )
    assert exc_sum.value.status_code == 400
    assert exc_sum.value.code == "INVALID_EXACT_SPLIT_TOTAL"
    assert exc_sum.value.details == {
        "total_amount": "100.00",
        "splits_sum": "99.99",
        "difference": "0.01",
    }

    # Thiếu amount -> 400 MISSING_SPLIT_AMOUNT
    with pytest.raises(BadRequestException) as exc_missing:
        calculate_exact_splits(
            total_amount=Decimal("100.00"),
            splits=[SplitInput(user_id=u1, amount=None)],
        )
    assert exc_missing.value.code == "MISSING_SPLIT_AMOUNT"

    # Số tiền âm -> 400 NEGATIVE_SPLIT_AMOUNT
    with pytest.raises(BadRequestException) as exc_neg:
        calculate_exact_splits(
            total_amount=Decimal("100.00"),
            splits=[
                SplitInput(user_id=u1, amount=Decimal("110.00")),
                SplitInput(user_id=u2, amount=Decimal("-10.00")),
            ],
        )
    assert exc_neg.value.code == "NEGATIVE_SPLIT_AMOUNT"


# ============================================================================
# PERCENTAGE + BR-02 + BR-03
# ============================================================================


def test_percentage_split_exact_and_with_rounding_remainder_to_creator() -> None:
    u1, u2, u3 = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()

    # Trường hợp chia chẵn 60% / 40%
    exact_res = calculate_expense_splits(
        total_amount=Decimal("250000.00"),
        split_type=SplitType.PERCENTAGE,
        splits=[
            SplitInput(user_id=u1, percentage=Decimal("60.00")),
            SplitInput(user_id=u2, percentage=Decimal("40.00")),
        ],
        created_by_user_id=u1,
    )
    assert exact_res == [
        CalculatedSplit(
            user_id=u1, amount=Decimal("150000.00"), percentage=Decimal("60.00")
        ),
        CalculatedSplit(
            user_id=u2, amount=Decimal("100000.00"), percentage=Decimal("40.00")
        ),
    ]

    # Trường hợp phát sinh số lẻ: 100.01 chia 50% / 50% -> 50.00 & 50.00 dư 0.01 dồn về creator (u2)
    rem_res = calculate_percentage_splits(
        total_amount=Decimal("100.01"),
        splits=[
            SplitInput(user_id=u1, percentage=Decimal("50.00")),
            SplitInput(user_id=u2, percentage=Decimal("50.00")),
        ],
        created_by_user_id=u2,
    )
    assert rem_res == [
        CalculatedSplit(
            user_id=u1, amount=Decimal("50.00"), percentage=Decimal("50.00")
        ),
        CalculatedSplit(
            user_id=u2, amount=Decimal("50.01"), percentage=Decimal("50.00")
        ),
    ]
    assert sum((s.amount for s in rem_res), Decimal("0.00")) == Decimal("100.01")

    # Trường hợp biên 0% cho creator: 1.01 chia (0%, 50%, 50%) không bao giờ tạo số tiền âm
    zero_creator_res = calculate_percentage_splits(
        total_amount=Decimal("1.01"),
        splits=[
            SplitInput(user_id=u1, percentage=Decimal("0.00")),
            SplitInput(user_id=u2, percentage=Decimal("50.00")),
            SplitInput(user_id=u3, percentage=Decimal("50.00")),
        ],
        created_by_user_id=u1,
    )
    assert all(s.amount >= Decimal("0.00") for s in zero_creator_res)
    assert sum((s.amount for s in zero_creator_res), Decimal("0.00")) == Decimal("1.01")


def test_percentage_split_rejects_invalid_sum_range_or_missing_percentage() -> None:
    u1, u2 = uuid.uuid4(), uuid.uuid4()

    # Tổng != 100.00% -> 400 INVALID_PERCENTAGE_SPLIT_TOTAL
    with pytest.raises(BadRequestException) as exc_sum:
        calculate_percentage_splits(
            total_amount=Decimal("100000.00"),
            splits=[
                SplitInput(user_id=u1, percentage=Decimal("60.00")),
                SplitInput(user_id=u2, percentage=Decimal("39.99")),
            ],
            created_by_user_id=u1,
        )
    assert exc_sum.value.status_code == 400
    assert exc_sum.value.code == "INVALID_PERCENTAGE_SPLIT_TOTAL"

    # Phần trăm ngoài [0.00, 100.00] -> 400 INVALID_SPLIT_PERCENTAGE_RANGE
    with pytest.raises(BadRequestException) as exc_range:
        calculate_percentage_splits(
            total_amount=Decimal("100000.00"),
            splits=[
                SplitInput(user_id=u1, percentage=Decimal("110.00")),
                SplitInput(user_id=u2, percentage=Decimal("-10.00")),
            ],
            created_by_user_id=u1,
        )
    assert exc_range.value.code == "INVALID_SPLIT_PERCENTAGE_RANGE"

    # Thiếu percentage -> 400 MISSING_SPLIT_PERCENTAGE
    with pytest.raises(BadRequestException) as exc_missing:
        calculate_percentage_splits(
            total_amount=Decimal("100000.00"),
            splits=[SplitInput(user_id=u1, percentage=None)],
            created_by_user_id=u1,
        )
    assert exc_missing.value.code == "MISSING_SPLIT_PERCENTAGE"


# ============================================================================
# STRICT DECIMAL / GUARDRAILS (CẤM FLOAT, TRÙNG USER, TOTAL <= 0, PRECISION > 2)
# ============================================================================


def test_strict_decimal_guards_reject_float_precision_gt_2_non_finite_and_invalid_args() -> None:
    u1 = uuid.uuid4()

    # Tuyệt đối cấm float (BR-01, NFR-04)
    with pytest.raises(TypeError, match="float"):
        calculate_equal_splits(100.0, [u1], u1)  # type: ignore[arg-type]

    with pytest.raises(TypeError, match="float"):
        calculate_exact_splits(
            Decimal("100.00"),
            [SplitInput(user_id=u1, amount=100.0)],  # type: ignore[arg-type]
        )

    with pytest.raises(TypeError, match="Decimal"):
        calculate_equal_splits("100.00", [u1], u1)  # type: ignore[arg-type]

    # Nhiều hơn 2 chữ số sau dấu phẩy -> 400 INVALID_DECIMAL_PRECISION
    with pytest.raises(BadRequestException) as exc_prec:
        calculate_equal_splits(Decimal("100.005"), [u1], u1)
    assert exc_prec.value.code == "INVALID_DECIMAL_PRECISION"

    # NaN / Infinity -> 400 INVALID_DECIMAL_VALUE
    with pytest.raises(BadRequestException) as exc_nan:
        calculate_equal_splits(Decimal("NaN"), [u1], u1)
    assert exc_nan.value.code == "INVALID_DECIMAL_VALUE"

    # Tổng <= 0 -> 400 INVALID_TOTAL_AMOUNT
    with pytest.raises(BadRequestException) as exc_zero:
        calculate_equal_splits(Decimal("0.00"), [u1], u1)
    assert exc_zero.value.code == "INVALID_TOTAL_AMOUNT"

    # Danh sách trống -> 400 EMPTY_SPLITS
    with pytest.raises(BadRequestException) as exc_empty:
        calculate_equal_splits(Decimal("100.00"), [], u1)
    assert exc_empty.value.code == "EMPTY_SPLITS"

    # Trùng user_id -> 400 DUPLICATE_SPLIT_PARTICIPANTS
    with pytest.raises(BadRequestException) as exc_dup:
        calculate_equal_splits(Decimal("100.00"), [u1, u1], u1)
    assert exc_dup.value.code == "DUPLICATE_SPLIT_PARTICIPANTS"

    # Sai split_type -> 400 INVALID_SPLIT_TYPE
    with pytest.raises(BadRequestException) as exc_type:
        calculate_expense_splits(
            total_amount=Decimal("100.00"),
            split_type="SHARES",
            splits=[SplitInput(u1)],
            created_by_user_id=u1,
        )
    assert exc_type.value.code == "INVALID_SPLIT_TYPE"
