import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from unittest.mock import MagicMock

import pytest
from redis.exceptions import RedisError
from sqlalchemy.dialects import postgresql

from app.core.exceptions import (
    BadRequestException,
    ForbiddenException,
    NotFoundException,
)
from app.models.category import Category
from app.models.expense import Expense, ExpenseSplit
from app.models.group import GroupMember
from app.models.user import User
from app.schemas.expense import ExpenseCreateRequest, ExpenseSplitItemRequest
from app.schemas.group import GroupRole
from app.services.expense_service import (
    build_monthly_analytics_cache_key,
    create_expense,
    list_group_expenses,
)
from app.services.expense_splitter import SplitType


def _build_payload(
    *,
    paid_by_user_id: uuid.UUID,
    splits: list[ExpenseSplitItemRequest],
    total_amount: str = "100000.00",
    split_type: SplitType = SplitType.EQUAL,
    category_id: int = 1,
) -> ExpenseCreateRequest:
    return ExpenseCreateRequest(
        title="Ăn tối lẩu gà lá é",
        total_amount=total_amount,  # type: ignore[arg-type]
        paid_by_user_id=paid_by_user_id,
        category_id=category_id,
        expense_date="2026-11-18T19:30:00Z",  # type: ignore[arg-type]
        split_type=split_type,
        splits=splits,
    )


def test_create_expense_equal_persists_expense_and_splits_in_single_transaction() -> None:
    # Arrange: 100000.00 chia đều 3 người, người tạo (u2) nhận phần dư 0.01 (33333.34)
    group_id = uuid.uuid4()
    u1, u2, u3 = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    category = Category(id=1, code="FOOD", name="Ăn uống")
    creator_membership = GroupMember(
        group_id=group_id, user_id=u2, role=GroupRole.MEMBER.value
    )

    db = MagicMock()
    db.scalar.side_effect = [creator_membership, category]
    db.execute.return_value.all.return_value = [
        (u1, "Nguyễn Văn A"),
        (u2, "Trần Thị B"),
        (u3, "Lê Văn C"),
    ]

    payload = _build_payload(
        paid_by_user_id=u1,
        total_amount="100000.00",
        split_type=SplitType.EQUAL,
        splits=[
            ExpenseSplitItemRequest(user_id=u1),
            ExpenseSplitItemRequest(user_id=u2),
            ExpenseSplitItemRequest(user_id=u3),
        ],
    )

    # Act
    result = create_expense(db, group_id, created_by_user_id=u2, payload=payload)

    # Assert ORM persistence & single transaction
    created_expense = db.add.call_args.args[0]
    created_splits = db.add_all.call_args.args[0]
    assert isinstance(created_expense, Expense)
    assert created_expense.group_id == group_id
    assert created_expense.paid_by_user_id == u1
    assert created_expense.created_by_user_id == u2
    assert created_expense.total_amount == Decimal("100000.00")

    assert len(created_splits) == 3
    assert all(isinstance(s, ExpenseSplit) for s in created_splits)
    assert all(s.expense_id == created_expense.id for s in created_splits)

    db.flush.assert_called_once()
    db.commit.assert_called_once()
    db.rollback.assert_not_called()

    # Assert response payload matches API contract (BR-02: u2 gets 33333.34)
    dumped = result.model_dump(mode="json")
    assert dumped["id"] == str(created_expense.id)
    assert dumped["group_id"] == str(group_id)
    assert dumped["total_amount"] == "100000.00"
    assert dumped["paid_by"] == {"id": str(u1), "full_name": "Nguyễn Văn A"}
    assert dumped["category"] == {"id": 1, "name": "Ăn uống"}
    assert dumped["expense_date"] == "2026-11-18T19:30:00Z"
    assert dumped["splits"] == [
        {
            "user_id": str(u1),
            "full_name": "Nguyễn Văn A",
            "amount": "33333.33",
            "percentage": None,
        },
        {
            "user_id": str(u2),
            "full_name": "Trần Thị B",
            "amount": "33333.34",
            "percentage": None,
        },
        {
            "user_id": str(u3),
            "full_name": "Lê Văn C",
            "amount": "33333.33",
            "percentage": None,
        },
    ]


def test_create_expense_rejects_outsider_403_and_missing_group_404() -> None:
    group_id = uuid.uuid4()
    outsider_id = uuid.uuid4()
    payload = _build_payload(
        paid_by_user_id=outsider_id,
        splits=[ExpenseSplitItemRequest(user_id=outsider_id)],
    )

    # Nhóm tồn tại nhưng người gọi không thuộc nhóm -> 403 GROUP_ACCESS_DENIED
    db_outsider = MagicMock()
    db_outsider.scalar.side_effect = [None, group_id]
    with pytest.raises(ForbiddenException) as exc_403:
        create_expense(db_outsider, group_id, outsider_id, payload)
    assert exc_403.value.status_code == 403
    assert exc_403.value.code == "GROUP_ACCESS_DENIED"
    db_outsider.commit.assert_not_called()

    # Nhóm không tồn tại -> 404 GROUP_NOT_FOUND
    db_no_group = MagicMock()
    db_no_group.scalar.side_effect = [None, None]
    with pytest.raises(NotFoundException) as exc_404:
        create_expense(db_no_group, group_id, outsider_id, payload)
    assert exc_404.value.status_code == 404
    assert exc_404.value.code == "GROUP_NOT_FOUND"


def test_create_expense_rejects_missing_category_404() -> None:
    group_id = uuid.uuid4()
    user_id = uuid.uuid4()
    membership = GroupMember(
        group_id=group_id, user_id=user_id, role=GroupRole.ADMIN.value
    )
    db = MagicMock()
    db.scalar.side_effect = [membership, None]  # có membership, không có category

    payload = _build_payload(
        paid_by_user_id=user_id,
        category_id=999,
        splits=[ExpenseSplitItemRequest(user_id=user_id)],
    )

    with pytest.raises(NotFoundException) as exc_info:
        create_expense(db, group_id, user_id, payload)

    assert exc_info.value.status_code == 404
    assert exc_info.value.code == "CATEGORY_NOT_FOUND"
    assert exc_info.value.details == {"category_id": 999}
    db.commit.assert_not_called()


def test_create_expense_rejects_non_member_payer_or_split_participant_with_400() -> None:
    group_id = uuid.uuid4()
    member_id = uuid.uuid4()
    outsider_payer = uuid.uuid4()
    outsider_split = uuid.uuid4()
    membership = GroupMember(
        group_id=group_id, user_id=member_id, role=GroupRole.MEMBER.value
    )
    category = Category(id=1, code="FOOD", name="Ăn uống")

    # Case 1: paid_by_user_id ở ngoài nhóm
    db_1 = MagicMock()
    db_1.scalar.side_effect = [membership, category]
    db_1.execute.return_value.all.return_value = [(member_id, "Member")]
    payload_1 = _build_payload(
        paid_by_user_id=outsider_payer,
        splits=[ExpenseSplitItemRequest(user_id=member_id)],
    )
    with pytest.raises(BadRequestException) as exc_1:
        create_expense(db_1, group_id, member_id, payload_1)
    assert exc_1.value.status_code == 400
    assert exc_1.value.code == "USERS_NOT_IN_GROUP"
    assert exc_1.value.details["invalid_user_ids"] == [str(outsider_payer)]

    # Case 2: user trong splits ở ngoài nhóm
    db_2 = MagicMock()
    db_2.scalar.side_effect = [membership, category]
    db_2.execute.return_value.all.return_value = [(member_id, "Member")]
    payload_2 = _build_payload(
        paid_by_user_id=member_id,
        splits=[
            ExpenseSplitItemRequest(user_id=member_id),
            ExpenseSplitItemRequest(user_id=outsider_split),
        ],
    )
    with pytest.raises(BadRequestException) as exc_2:
        create_expense(db_2, group_id, member_id, payload_2)
    assert exc_2.value.status_code == 400
    assert exc_2.value.code == "USERS_NOT_IN_GROUP"
    assert exc_2.value.details["invalid_user_ids"] == [str(outsider_split)]
    db_2.commit.assert_not_called()


def test_create_expense_propagates_splitter_error_and_rolls_back_on_db_failure() -> None:
    group_id = uuid.uuid4()
    u1, u2 = uuid.uuid4(), uuid.uuid4()
    membership = GroupMember(group_id=group_id, user_id=u1, role=GroupRole.ADMIN.value)
    category = Category(id=1, code="FOOD", name="Ăn uống")

    # Case 1: Lỗi tổng EXACT không khớp từ E2-T1 -> không ghi DB
    db_bad_split = MagicMock()
    db_bad_split.scalar.side_effect = [membership, category]
    db_bad_split.execute.return_value.all.return_value = [(u1, "A"), (u2, "B")]
    bad_exact_payload = _build_payload(
        paid_by_user_id=u1,
        total_amount="100.00",
        split_type=SplitType.EXACT,
        splits=[
            ExpenseSplitItemRequest(user_id=u1, amount="50.00"),  # type: ignore[arg-type]
            ExpenseSplitItemRequest(user_id=u2, amount="49.99"),  # type: ignore[arg-type]
        ],
    )
    with pytest.raises(BadRequestException) as exc_split:
        create_expense(db_bad_split, group_id, u1, bad_exact_payload)
    assert exc_split.value.code == "INVALID_EXACT_SPLIT_TOTAL"
    db_bad_split.add.assert_not_called()
    db_bad_split.commit.assert_not_called()

    # Case 2: Lỗi DB khi commit -> rollback toàn bộ transaction
    db_fail = MagicMock()
    db_fail.scalar.side_effect = [membership, category]
    db_fail.execute.return_value.all.return_value = [(u1, "A"), (u2, "B")]
    db_fail.commit.side_effect = RuntimeError("Simulated DB commit failure")
    valid_payload = _build_payload(
        paid_by_user_id=u1,
        total_amount="100.00",
        split_type=SplitType.PERCENTAGE,
        splits=[
            ExpenseSplitItemRequest(user_id=u1, percentage="60.00"),  # type: ignore[arg-type]
            ExpenseSplitItemRequest(user_id=u2, percentage="40.00"),  # type: ignore[arg-type]
        ],
    )
    with pytest.raises(RuntimeError, match="Simulated DB commit failure"):
        create_expense(db_fail, group_id, u1, valid_payload)
    db_fail.rollback.assert_called_once()


def test_create_expense_invalidates_redis_analytics_key_only_after_commit() -> None:
    group_id = uuid.uuid4()
    u1, u2 = uuid.uuid4(), uuid.uuid4()
    membership = GroupMember(group_id=group_id, user_id=u1, role=GroupRole.ADMIN.value)
    category = Category(id=1, code="FOOD", name="Ăn uống")

    # Case 1: Commit thành công -> xóa đúng khóa analytics:group:{group_id}:{year}-{month} (theo UTC)
    # 2026-02-01T02:00:00+07:00 == 2026-01-31T19:00:00Z -> tháng UTC là 2026-01
    db_ok = MagicMock()
    db_ok.scalar.side_effect = [membership, category]
    db_ok.execute.return_value.all.return_value = [(u1, "A"), (u2, "B")]
    mock_redis_ok = MagicMock()

    payload_utc_boundary = ExpenseCreateRequest(
        title="Chi tiêu cuối tháng UTC",
        total_amount="200000.00",  # type: ignore[arg-type]
        paid_by_user_id=u1,
        category_id=1,
        expense_date="2026-02-01T02:00:00+07:00",  # type: ignore[arg-type]
        split_type=SplitType.EQUAL,
        splits=[
            ExpenseSplitItemRequest(user_id=u1),
            ExpenseSplitItemRequest(user_id=u2),
        ],
    )

    create_expense(
        db_ok,
        group_id,
        u1,
        payload_utc_boundary,
        redis_client=mock_redis_ok,
    )

    expected_key = build_monthly_analytics_cache_key(group_id, 2026, 1)
    assert expected_key == f"analytics:group:{group_id}:2026-01"
    mock_redis_ok.delete.assert_called_once_with(expected_key)

    # Case 2: Commit thất bại -> rollback và TUYỆT ĐỐI KHÔNG xóa cache Redis
    db_fail = MagicMock()
    db_fail.scalar.side_effect = [membership, category]
    db_fail.execute.return_value.all.return_value = [(u1, "A"), (u2, "B")]
    db_fail.commit.side_effect = RuntimeError("DB failure")
    mock_redis_fail = MagicMock()

    with pytest.raises(RuntimeError, match="DB failure"):
        create_expense(
            db_fail,
            group_id,
            u1,
            payload_utc_boundary,
            redis_client=mock_redis_fail,
        )

    db_fail.rollback.assert_called_once()
    mock_redis_fail.delete.assert_not_called()

    # Case 3: DB đã commit nhưng Redis gặp lỗi mạng -> ghi log và vẫn trả thành công (không trả 500)
    db_redis_down = MagicMock()
    db_redis_down.scalar.side_effect = [membership, category]
    db_redis_down.execute.return_value.all.return_value = [(u1, "A"), (u2, "B")]
    mock_redis_down = MagicMock()
    mock_redis_down.delete.side_effect = RedisError("Redis connection refused")

    res = create_expense(
        db_redis_down,
        group_id,
        u1,
        payload_utc_boundary,
        redis_client=mock_redis_down,
    )
    assert res.total_amount == Decimal("200000.00")
    mock_redis_down.delete.assert_called_once_with(expected_key)


def _compile_pg_sql(stmt: object) -> str:
    return str(
        stmt.compile(  # type: ignore[attr-defined]
            dialect=postgresql.dialect(),
            compile_kwargs={"literal_binds": False},
        )
    )


def test_list_group_expenses_rejects_outsider_403_and_missing_group_404() -> None:
    group_id = uuid.uuid4()
    outsider_id = uuid.uuid4()

    db_outsider = MagicMock()
    db_outsider.scalar.side_effect = [None, group_id]
    with pytest.raises(ForbiddenException) as exc_403:
        list_group_expenses(db_outsider, group_id, outsider_id)
    assert exc_403.value.status_code == 403
    assert exc_403.value.code == "GROUP_ACCESS_DENIED"
    db_outsider.scalars.assert_not_called()

    db_missing = MagicMock()
    db_missing.scalar.side_effect = [None, None]
    with pytest.raises(NotFoundException) as exc_404:
        list_group_expenses(db_missing, group_id, outsider_id)
    assert exc_404.value.status_code == 404
    assert exc_404.value.code == "GROUP_NOT_FOUND"
    db_missing.scalars.assert_not_called()


def test_list_group_expenses_rejects_invalid_date_range_and_pagination() -> None:
    group_id = uuid.uuid4()
    user_id = uuid.uuid4()
    membership = GroupMember(
        group_id=group_id, user_id=user_id, role=GroupRole.MEMBER.value
    )

    # from_date (10:00Z) > to_date (15:00+07:00 == 08:00Z) -> 400 INVALID_DATE_RANGE
    db_bad_range = MagicMock()
    db_bad_range.scalar.return_value = membership
    with pytest.raises(BadRequestException) as exc_range:
        list_group_expenses(
            db_bad_range,
            group_id,
            user_id,
            from_date=datetime(2026, 11, 18, 10, 0, 0, tzinfo=timezone.utc),
            to_date=datetime(2026, 11, 18, 15, 0, 0, tzinfo=timezone(timedelta(hours=7))),
        )
    assert exc_range.value.status_code == 400
    assert exc_range.value.code == "INVALID_DATE_RANGE"
    assert exc_range.value.details == {
        "from_date": "2026-11-18T10:00:00Z",
        "to_date": "2026-11-18T08:00:00Z",
    }
    db_bad_range.scalars.assert_not_called()

    # Tham số phân trang ngoài biên -> 400 INVALID_PAGINATION
    for bad_page, bad_limit in ((0, 20), (1, 0), (1, 101)):
        db_bad_page = MagicMock()
        db_bad_page.scalar.return_value = membership
        with pytest.raises(BadRequestException) as exc_page:
            list_group_expenses(
                db_bad_page,
                group_id,
                user_id,
                page=bad_page,
                limit=bad_limit,
            )
        assert exc_page.value.status_code == 400
        assert exc_page.value.code == "INVALID_PAGINATION"


def test_list_group_expenses_applies_dynamic_filters_sorting_pagination_and_eager_loading() -> None:
    group_id = uuid.uuid4()
    u1_id = uuid.uuid4()
    u2_id = uuid.uuid4()
    expense_id = uuid.uuid4()
    membership = GroupMember(
        group_id=group_id, user_id=u1_id, role=GroupRole.MEMBER.value
    )

    user_1 = User(
        id=u1_id,
        email="a@example.com",
        password_hash="hidden-hash-1",
        full_name="Nguyễn Văn A",
    )
    user_2 = User(
        id=u2_id,
        email="b@example.com",
        password_hash="hidden-hash-2",
        full_name="Trần Thị B",
    )
    category = Category(id=1, code="FOOD", name="Ăn uống")

    expense_orm = Expense(
        id=expense_id,
        group_id=group_id,
        paid_by_user_id=u1_id,
        created_by_user_id=u1_id,
        category_id=1,
        title="Ăn tối lẩu gà lá é",
        total_amount=Decimal("200000.00"),
        split_type="EQUAL",
        expense_date=datetime(2026, 11, 18, 19, 30, 0, tzinfo=timezone.utc),
    )
    expense_orm.paid_by = user_1
    expense_orm.category = category
    split_1 = ExpenseSplit(
        expense_id=expense_id,
        user_id=u1_id,
        amount=Decimal("100000.00"),
        percentage=None,
    )
    split_1.user = user_1
    split_2 = ExpenseSplit(
        expense_id=expense_id,
        user_id=u2_id,
        amount=Decimal("100000.00"),
        percentage=None,
    )
    split_2.user = user_2
    expense_orm.splits = [split_1, split_2]

    db = MagicMock()
    # Call 1: require_group_member -> membership; Call 2: count_stmt -> 25
    db.scalar.side_effect = [membership, 25]
    db.scalars.return_value.all.return_value = [expense_orm]

    from_dt = datetime(2026, 11, 1, 0, 0, 0)  # naive -> tự chuẩn hóa UTC
    to_dt = datetime(2026, 11, 30, 23, 59, 59, tzinfo=timezone.utc)

    result = list_group_expenses(
        db,
        group_id,
        u1_id,
        user_id=u1_id,
        category_id=1,
        from_date=from_dt,
        to_date=to_dt,
        page=2,
        limit=10,
    )

    # Kiểm tra SQL COUNT áp dụng đủ bộ lọc động
    count_stmt = db.scalar.call_args_list[1].args[0]
    count_sql = _compile_pg_sql(count_stmt)
    assert "count(expenses.id)" in count_sql
    assert "expenses.group_id =" in count_sql
    assert "expenses.paid_by_user_id =" in count_sql
    assert "expenses.category_id =" in count_sql
    assert "expenses.expense_date >=" in count_sql
    assert "expenses.expense_date <=" in count_sql

    # Kiểm tra SQL SELECT áp dụng joinedload + selectinload + ORDER BY expense_date DESC + LIMIT/OFFSET
    data_stmt = db.scalars.call_args.args[0]
    data_sql = _compile_pg_sql(data_stmt)
    assert "LEFT OUTER JOIN users" in data_sql
    assert "LEFT OUTER JOIN categories" in data_sql
    assert (
        "ORDER BY expenses.expense_date DESC, expenses.created_at DESC, expenses.id DESC"
        in data_sql
    )
    assert "LIMIT" in data_sql
    assert "OFFSET" in data_sql

    # Kiểm tra đủ chiến lược Eager Loading:
    # joinedload(paid_by), joinedload(category), selectinload(splits).joinedload(user)
    loader_strategies = {
        str(bound.path): bound.strategy
        for opt in data_stmt._with_options
        for bound in opt.context
    }
    assert any(
        "Expense.paid_by" in path and strategy == (("lazy", "joined"),)
        for path, strategy in loader_strategies.items()
    )
    assert any(
        "Expense.category" in path and strategy == (("lazy", "joined"),)
        for path, strategy in loader_strategies.items()
    )
    assert any(
        path.endswith("Expense.splits -> Mapper[ExpenseSplit(expense_splits)]]")
        and strategy == (("lazy", "selectin"),)
        for path, strategy in loader_strategies.items()
    )
    assert any(
        "Expense.splits" in path
        and "ExpenseSplit.user" in path
        and strategy == (("lazy", "joined"),)
        for path, strategy in loader_strategies.items()
    )

    # Kiểm tra response mapping & metadata phân trang
    dumped = result.model_dump(mode="json")
    assert dumped["meta"] == {
        "page": 2,
        "limit": 10,
        "total_items": 25,
        "total_pages": 3,
    }
    assert len(dumped["items"]) == 1
    assert dumped["items"][0]["id"] == str(expense_id)
    assert dumped["items"][0]["total_amount"] == "200000.00"
    assert dumped["items"][0]["paid_by"] == {"id": str(u1_id), "full_name": "Nguyễn Văn A"}
    assert dumped["items"][0]["category"] == {"id": 1, "name": "Ăn uống"}
    assert [s["full_name"] for s in dumped["items"][0]["splits"]] == [
        "Nguyễn Văn A",
        "Trần Thị B",
    ]


def test_list_group_expenses_short_circuits_when_empty_or_page_out_of_range() -> None:
    group_id = uuid.uuid4()
    user_id = uuid.uuid4()
    membership = GroupMember(
        group_id=group_id, user_id=user_id, role=GroupRole.ADMIN.value
    )

    # Case 1: total_items == 0 -> bỏ qua truy vấn SELECT danh sách
    db_empty = MagicMock()
    db_empty.scalar.side_effect = [membership, 0]
    res_empty = list_group_expenses(db_empty, group_id, user_id, page=1, limit=20)
    assert res_empty.items == []
    assert res_empty.meta.model_dump() == {
        "page": 1,
        "limit": 20,
        "total_items": 0,
        "total_pages": 0,
    }
    db_empty.scalars.assert_not_called()

    # Case 2: offset >= total_items (page=3, limit=10, total_items=15) -> trả items rỗng & giữ đúng meta
    db_past_end = MagicMock()
    db_past_end.scalar.side_effect = [membership, 15]
    res_past = list_group_expenses(db_past_end, group_id, user_id, page=3, limit=10)
    assert res_past.items == []
    assert res_past.meta.model_dump() == {
        "page": 3,
        "limit": 10,
        "total_items": 15,
        "total_pages": 2,
    }
    db_past_end.scalars.assert_not_called()
