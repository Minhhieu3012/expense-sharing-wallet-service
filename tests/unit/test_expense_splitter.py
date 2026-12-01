import ast
import inspect
import uuid
from decimal import Decimal

import pytest

from app.core.exceptions import AppException, BadRequestException
from app.services import expense_splitter
from app.services.expense_splitter import (
    CalculatedSplit,
    SplitInput,
    SplitType,
    ValidatedSplitInputs,
    calculate_equal_splits,
    calculate_exact_splits,
    calculate_expense_splits,
    calculate_percentage_splits,
    validate_split_inputs,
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


def test_equal_split_fallback_priority_payer_then_smallest_sorted_user_id() -> None:
    # Dùng các UUID cố định không theo thứ tự tăng dần để kiểm chứng tính tất định
    u_high = uuid.UUID("ffffffff-0000-4000-8000-000000000003")
    u_mid = uuid.UUID("88888888-0000-4000-8000-000000000002")
    u_low = uuid.UUID("11111111-0000-4000-8000-000000000001")
    outsider_creator = uuid.UUID("00000000-0000-4000-8000-000000000099")
    outsider_payer = uuid.UUID("00000000-0000-4000-8000-000000000088")

    # Fallback 1: creator không tham gia nhưng paid_by_user_id (u_mid) có mặt -> cộng dư 0.02 cho u_mid
    res_payer = calculate_equal_splits(
        total_amount=Decimal("200.00"),
        participant_ids=[u_high, u_mid, u_low],
        created_by_user_id=outsider_creator,
        paid_by_user_id=u_mid,
    )
    assert res_payer == [
        CalculatedSplit(user_id=u_high, amount=Decimal("66.66"), percentage=None),
        CalculatedSplit(user_id=u_mid, amount=Decimal("66.68"), percentage=None),
        CalculatedSplit(user_id=u_low, amount=Decimal("66.66"), percentage=None),
    ]
    assert sum((s.amount for s in res_payer), Decimal("0.00")) == Decimal("200.00")

    # Fallback 2: cả creator lẫn paid_by_user_id đều không tham gia -> chọn người có user_id nhỏ nhất (u_low),
    # bất kể thứ tự truyền mảng [u_high, u_mid, u_low]
    res_sorted = calculate_equal_splits(
        total_amount=Decimal("200.00"),
        participant_ids=[u_high, u_mid, u_low],
        created_by_user_id=outsider_creator,
        paid_by_user_id=outsider_payer,
    )
    assert res_sorted == [
        CalculatedSplit(user_id=u_high, amount=Decimal("66.66"), percentage=None),
        CalculatedSplit(user_id=u_mid, amount=Decimal("66.66"), percentage=None),
        CalculatedSplit(user_id=u_low, amount=Decimal("66.68"), percentage=None),
    ]
    assert sum((s.amount for s in res_sorted), Decimal("0.00")) == Decimal("200.00")

    # Kiểm chứng cùng quy tắc dự phòng cho chế độ PERCENTAGE (100.01 chia 50%/50%)
    res_pct_payer = calculate_expense_splits(
        total_amount=Decimal("100.01"),
        split_type=SplitType.PERCENTAGE,
        splits=[
            SplitInput(user_id=u_high, percentage=Decimal("50.00")),
            SplitInput(user_id=u_low, percentage=Decimal("50.00")),
        ],
        created_by_user_id=outsider_creator,
        paid_by_user_id=u_high,
    )
    assert res_pct_payer == [
        CalculatedSplit(
            user_id=u_high, amount=Decimal("50.01"), percentage=Decimal("50.00")
        ),
        CalculatedSplit(
            user_id=u_low, amount=Decimal("50.00"), percentage=Decimal("50.00")
        ),
    ]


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


def test_equal_split_seven_way_and_large_numeric_15_2_stay_exact() -> None:
    # 100.000,00 / 7 = 14.285,71 dư 0,03 -> creator nhận 14.285,74
    participants = [uuid.uuid4() for _ in range(7)]
    creator = participants[4]

    res_7 = calculate_equal_splits(
        total_amount=Decimal("100000.00"),
        participant_ids=participants,
        created_by_user_id=creator,
    )
    assert sum((s.amount for s in res_7), Decimal("0.00")) == Decimal("100000.00")
    for s in res_7:
        expected = Decimal("14285.74") if s.user_id == creator else Decimal("14285.71")
        assert s.amount == expected

    # Kiểm chứng biên lớn NUMERIC(15, 2) chia 7 vẫn khớp tuyệt đối
    big_total = Decimal("999999999999.99")
    res_big = calculate_equal_splits(
        total_amount=big_total,
        participant_ids=participants,
        created_by_user_id=creator,
    )
    assert sum((s.amount for s in res_big), Decimal("0.00")) == big_total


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

    # Trường hợp biên: một thành viên chịu 0.00 vẫn hợp lệ (amount >= 0.00)
    zero_share_res = calculate_exact_splits(
        total_amount=Decimal("100.00"),
        splits=[
            SplitInput(user_id=u1, amount=Decimal("100.00")),
            SplitInput(user_id=u2, amount=Decimal("0.00")),
        ],
    )
    assert zero_share_res == [
        CalculatedSplit(user_id=u1, amount=Decimal("100.00"), percentage=None),
        CalculatedSplit(user_id=u2, amount=Decimal("0.00"), percentage=None),
    ]


def test_exact_split_rejects_mismatched_sum_negative_or_missing_amount() -> None:
    u1, u2 = uuid.uuid4(), uuid.uuid4()

    # Tổng chia thiếu 0.01 (99.99 vs 100.00) -> 400 INVALID_EXACT_SPLIT_TOTAL
    with pytest.raises(BadRequestException) as exc_under:
        calculate_exact_splits(
            total_amount=Decimal("100.00"),
            splits=[
                SplitInput(user_id=u1, amount=Decimal("50.00")),
                SplitInput(user_id=u2, amount=Decimal("49.99")),
            ],
        )
    assert exc_under.value.status_code == 400
    assert exc_under.value.code == "INVALID_EXACT_SPLIT_TOTAL"
    assert exc_under.value.details == {
        "total_amount": "100.00",
        "splits_sum": "99.99",
        "difference": "0.01",
    }

    # Tổng chia dư 0.01 (100.01 vs 100.00) -> 400 INVALID_EXACT_SPLIT_TOTAL
    with pytest.raises(BadRequestException) as exc_over:
        calculate_exact_splits(
            total_amount=Decimal("100.00"),
            splits=[
                SplitInput(user_id=u1, amount=Decimal("50.00")),
                SplitInput(user_id=u2, amount=Decimal("50.01")),
            ],
        )
    assert exc_over.value.status_code == 400
    assert exc_over.value.code == "INVALID_EXACT_SPLIT_TOTAL"
    assert exc_over.value.details == {
        "total_amount": "100.00",
        "splits_sum": "100.01",
        "difference": "-0.01",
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

    # Trường hợp 3 người phát sinh dư 0.02: 100.03 chia 33.33% / 33.33% / 33.34%
    three_way_pct = calculate_percentage_splits(
        total_amount=Decimal("100.03"),
        splits=[
            SplitInput(user_id=u1, percentage=Decimal("33.33")),
            SplitInput(user_id=u2, percentage=Decimal("33.33")),
            SplitInput(user_id=u3, percentage=Decimal("33.34")),
        ],
        created_by_user_id=u3,
    )
    assert three_way_pct == [
        CalculatedSplit(
            user_id=u1, amount=Decimal("33.33"), percentage=Decimal("33.33")
        ),
        CalculatedSplit(
            user_id=u2, amount=Decimal("33.33"), percentage=Decimal("33.33")
        ),
        CalculatedSplit(
            user_id=u3, amount=Decimal("33.37"), percentage=Decimal("33.34")
        ),
    ]
    assert sum((s.amount for s in three_way_pct), Decimal("0.00")) == Decimal("100.03")


def test_percentage_split_rejects_invalid_sum_range_or_missing_percentage() -> None:
    u1, u2 = uuid.uuid4(), uuid.uuid4()

    # Tổng lệch 0.01% (99.99% và 100.01%) -> 400 INVALID_PERCENTAGE_SPLIT_TOTAL
    for pct_1, pct_2, expected_actual in (
        (Decimal("60.00"), Decimal("39.99"), "99.99"),
        (Decimal("60.00"), Decimal("40.01"), "100.01"),
    ):
        with pytest.raises(BadRequestException) as exc_sum:
            calculate_percentage_splits(
                total_amount=Decimal("100000.00"),
                splits=[
                    SplitInput(user_id=u1, percentage=pct_1),
                    SplitInput(user_id=u2, percentage=pct_2),
                ],
                created_by_user_id=u1,
            )
        assert exc_sum.value.status_code == 400
        assert exc_sum.value.code == "INVALID_PERCENTAGE_SPLIT_TOTAL"
        assert exc_sum.value.details == {
            "expected_percentage": "100.00",
            "actual_percentage": expected_actual,
        }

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


@pytest.mark.parametrize("split_type", [SplitType.EQUAL, SplitType.EXACT, SplitType.PERCENTAGE])
def test_common_input_validator_enforces_all_rules_across_all_three_modes(
    split_type: SplitType,
) -> None:
    u1, u2 = uuid.uuid4(), uuid.uuid4()

    # 1. total_amount <= 0.00 -> AppException (400 INVALID_TOTAL_AMOUNT)
    for bad_total in (Decimal("0.00"), Decimal("-50000.00")):
        with pytest.raises(AppException) as exc_total:
            calculate_expense_splits(
                total_amount=bad_total,
                split_type=split_type,
                splits=[SplitInput(user_id=u1, amount=Decimal("10.00"), percentage=Decimal("100.00"))],
                created_by_user_id=u1,
            )
        assert exc_total.value.status_code == 400
        assert exc_total.value.code == "INVALID_TOTAL_AMOUNT"

    # 2. Danh sách người chia rỗng -> AppException (400 EMPTY_SPLITS)
    with pytest.raises(AppException) as exc_empty:
        calculate_expense_splits(
            total_amount=Decimal("100.00"),
            split_type=split_type,
            splits=[],
            created_by_user_id=u1,
        )
    assert exc_empty.value.status_code == 400
    assert exc_empty.value.code == "EMPTY_SPLITS"

    # 3. Trùng user_id trong cùng khoản chi -> AppException (400 DUPLICATE_SPLIT_PARTICIPANTS)
    with pytest.raises(AppException) as exc_dup:
        calculate_expense_splits(
            total_amount=Decimal("100.00"),
            split_type=split_type,
            splits=[
                SplitInput(user_id=u1, amount=Decimal("50.00"), percentage=Decimal("50.00")),
                SplitInput(user_id=u1, amount=Decimal("50.00"), percentage=Decimal("50.00")),
            ],
            created_by_user_id=u1,
        )
    assert exc_dup.value.status_code == 400
    assert exc_dup.value.code == "DUPLICATE_SPLIT_PARTICIPANTS"

    # 4. Số tiền từng phần âm -> bị chặn ở CẢ 3 chế độ (kể cả EQUAL/PERCENTAGE)
    with pytest.raises(AppException) as exc_neg_amt:
        calculate_expense_splits(
            total_amount=Decimal("100.00"),
            split_type=split_type,
            splits=[
                SplitInput(user_id=u1, amount=Decimal("-1.00"), percentage=Decimal("50.00")),
                SplitInput(user_id=u2, amount=Decimal("101.00"), percentage=Decimal("50.00")),
            ],
            created_by_user_id=u1,
        )
    assert exc_neg_amt.value.status_code == 400
    assert exc_neg_amt.value.code == "NEGATIVE_SPLIT_AMOUNT"

    # 5. Tỷ lệ phần trăm ngoài [0.00, 100.00] -> bị chặn ở CẢ 3 chế độ (kể cả EQUAL/EXACT)
    for bad_pct in (Decimal("-0.01"), Decimal("100.01")):
        with pytest.raises(AppException) as exc_pct:
            calculate_expense_splits(
                total_amount=Decimal("100.00"),
                split_type=split_type,
                splits=[
                    SplitInput(user_id=u1, amount=Decimal("50.00"), percentage=bad_pct),
                    SplitInput(user_id=u2, amount=Decimal("50.00"), percentage=Decimal("50.00")),
                ],
                created_by_user_id=u1,
            )
        assert exc_pct.value.status_code == 400
        assert exc_pct.value.code == "INVALID_SPLIT_PERCENTAGE_RANGE"


def test_validate_split_inputs_returns_normalized_two_decimal_values() -> None:
    u1, u2 = uuid.uuid4(), uuid.uuid4()

    validated = validate_split_inputs(
        total_amount=Decimal("100"),
        splits=[
            SplitInput(user_id=u1, amount=Decimal("-0.00"), percentage=Decimal("0")),
            SplitInput(user_id=u2, amount=Decimal("100.0"), percentage=Decimal("100")),
        ],
    )

    assert isinstance(validated, ValidatedSplitInputs)
    assert validated.total_amount == Decimal("100.00")
    assert str(validated.splits[0].amount) == "0.00"
    assert str(validated.splits[0].percentage) == "0.00"
    assert str(validated.splits[1].amount) == "100.00"
    assert str(validated.splits[1].percentage) == "100.00"
