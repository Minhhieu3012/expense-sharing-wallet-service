import json
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest
from pydantic import BaseModel, ValidationError

from app.models.category import Category
from app.models.expense import Expense, ExpenseSplit
from app.models.user import User
from app.schemas.common import MAX_LIMIT, PaginatedResponse, PaginationMeta
from app.schemas.expense import (
    ExpenseCreateRequest,
    ExpenseListResponse,
    ExpenseResponse,
    ExpenseSplitItemRequest,
)
from app.services.expense_splitter import SplitType


def test_expense_create_request_parses_decimal_strings_and_normalizes_utc_date() -> None:
    u1, u2 = uuid.uuid4(), uuid.uuid4()

    payload = ExpenseCreateRequest(
        title="  Ăn tối lẩu gà lá é  ",
        total_amount="300000.00",  # type: ignore[arg-type]
        paid_by_user_id=u1,
        category_id=1,
        expense_date="2026-11-19T02:30:00+07:00",  # type: ignore[arg-type]
        split_type=SplitType.EXACT,
        splits=[
            ExpenseSplitItemRequest(user_id=u1, amount="200000.00"),  # type: ignore[arg-type]
            ExpenseSplitItemRequest(user_id=u2, amount="100000"),  # type: ignore[arg-type]
        ],
    )

    assert payload.title == "Ăn tối lẩu gà lá é"
    assert payload.total_amount == Decimal("300000.00")
    assert isinstance(payload.total_amount, Decimal)
    assert payload.expense_date == datetime(2026, 11, 18, 19, 30, 0, tzinfo=timezone.utc)
    assert payload.splits[0].amount == Decimal("200000.00")
    assert payload.splits[1].amount == Decimal("100000.00")


def test_expense_create_request_rejects_float_naive_date_and_invalid_bounds() -> None:
    u1 = str(uuid.uuid4())
    valid_base = {
        "title": "Ăn trưa",
        "total_amount": "150000.00",
        "paid_by_user_id": u1,
        "category_id": 1,
        "expense_date": "2026-11-18T12:00:00Z",
        "split_type": "EQUAL",
        "splits": [{"user_id": u1}],
    }

    # 1. Cấm truyền float cho total_amount, amount, percentage
    with pytest.raises(ValidationError):
        ExpenseCreateRequest(**{**valid_base, "total_amount": 150000.5})
    with pytest.raises(ValidationError):
        ExpenseCreateRequest(
            **{**valid_base, "split_type": "EXACT", "splits": [{"user_id": u1, "amount": 150000.5}]}
        )
    with pytest.raises(ValidationError):
        ExpenseCreateRequest(
            **{
                **valid_base,
                "split_type": "PERCENTAGE",
                "splits": [{"user_id": u1, "percentage": 50.5}],
            }
        )

    # 2. Cấm quá 2 chữ số sau dấu phẩy hoặc <= 0
    for bad_total in ("0.00", "-100.00", "100.005", "not-a-number", ""):
        with pytest.raises(ValidationError):
            ExpenseCreateRequest(**{**valid_base, "total_amount": bad_total})

    # 3. Cấm expense_date thiếu múi giờ (naive)
    with pytest.raises(ValidationError):
        ExpenseCreateRequest(**{**valid_base, "expense_date": "2026-11-18T12:00:00"})

    # 4. Cấm title rỗng, category_id <= 0, splits rỗng, amount < 0, percentage > 100
    with pytest.raises(ValidationError):
        ExpenseCreateRequest(**{**valid_base, "title": "   "})
    with pytest.raises(ValidationError):
        ExpenseCreateRequest(**{**valid_base, "category_id": 0})
    with pytest.raises(ValidationError):
        ExpenseCreateRequest(**{**valid_base, "splits": []})
    with pytest.raises(ValidationError):
        ExpenseCreateRequest(
            **{**valid_base, "splits": [{"user_id": u1, "amount": "-1.00"}]}
        )
    with pytest.raises(ValidationError):
        ExpenseCreateRequest(
            **{**valid_base, "splits": [{"user_id": u1, "percentage": "100.01"}]}
        )


def test_expense_response_from_orm_matches_api_contract_with_nested_objects_and_money_strings() -> None:
    expense_id = uuid.UUID("770e8400-e29b-41d4-a716-446655440099")
    group_id = uuid.UUID("880e8400-e29b-41d4-a716-446655440010")
    u1_id = uuid.UUID("550e8400-e29b-41d4-a716-446655440001")
    u2_id = uuid.UUID("550e8400-e29b-41d4-a716-446655440002")

    user_1 = User(
        id=u1_id,
        email="a@example.com",
        password_hash="secret-hash-1",
        full_name="Nguyễn Văn A",
    )
    user_2 = User(
        id=u2_id,
        email="b@example.com",
        password_hash="secret-hash-2",
        full_name="Trần Thị B",
    )
    category = Category(id=1, code="FOOD", name="Ăn uống")

    vn_tz = timezone(timedelta(hours=7))
    expense_orm = Expense(
        id=expense_id,
        group_id=group_id,
        paid_by_user_id=u1_id,
        created_by_user_id=u1_id,
        category_id=1,
        title="Ăn tối lẩu gà lá é",
        total_amount=Decimal("300000"),
        split_type="PERCENTAGE",
        expense_date=datetime(2026, 11, 19, 2, 30, 0, tzinfo=vn_tz),
    )
    expense_orm.paid_by = user_1
    expense_orm.category = category

    split_1 = ExpenseSplit(
        expense_id=expense_id,
        user_id=u1_id,
        amount=Decimal("180000"),
        percentage=Decimal("60"),
    )
    split_1.user = user_1
    split_2 = ExpenseSplit(
        expense_id=expense_id,
        user_id=u2_id,
        amount=Decimal("120000.0"),
        percentage=Decimal("40.0"),
    )
    split_2.user = user_2
    expense_orm.splits = [split_1, split_2]

    response = ExpenseResponse.from_orm_expense(expense_orm)
    json_data = json.loads(response.model_dump_json())

    assert json_data == {
        "id": "770e8400-e29b-41d4-a716-446655440099",
        "group_id": "880e8400-e29b-41d4-a716-446655440010",
        "title": "Ăn tối lẩu gà lá é",
        "total_amount": "300000.00",
        "split_type": "PERCENTAGE",
        "paid_by": {
            "id": "550e8400-e29b-41d4-a716-446655440001",
            "full_name": "Nguyễn Văn A",
        },
        "category": {
            "id": 1,
            "name": "Ăn uống",
        },
        "splits": [
            {
                "user_id": "550e8400-e29b-41d4-a716-446655440001",
                "full_name": "Nguyễn Văn A",
                "amount": "180000.00",
                "percentage": "60.00",
            },
            {
                "user_id": "550e8400-e29b-41d4-a716-446655440002",
                "full_name": "Trần Thị B",
                "amount": "120000.00",
                "percentage": "40.00",
            },
        ],
        "expense_date": "2026-11-18T19:30:00Z",
    }
    assert "secret-hash" not in json.dumps(json_data)


@pytest.mark.parametrize(
    ("page", "limit", "total_items", "expected_total_pages"),
    [
        (1, 20, 0, 0),
        (1, 20, 1, 1),
        (1, 20, 20, 1),
        (1, 20, 21, 2),
        (1, 20, 250, 13),
        (2, MAX_LIMIT, 100, 1),
        (3, MAX_LIMIT, 201, 3),
    ],
)
def test_pagination_meta_build_calculates_total_pages_accurately(
    page: int,
    limit: int,
    total_items: int,
    expected_total_pages: int,
) -> None:
    meta = PaginationMeta.build(page=page, limit=limit, total_items=total_items)

    assert meta.page == page
    assert meta.limit == limit
    assert meta.total_items == total_items
    assert meta.total_pages == expected_total_pages


def test_pagination_meta_rejects_invalid_bounds() -> None:
    with pytest.raises(ValidationError):
        PaginationMeta.build(page=0, limit=20, total_items=10)
    with pytest.raises(ValidationError):
        PaginationMeta.build(page=1, limit=0, total_items=10)
    with pytest.raises(ValidationError):
        PaginationMeta.build(page=1, limit=MAX_LIMIT + 1, total_items=10)
    with pytest.raises(ValidationError):
        PaginationMeta.build(page=1, limit=20, total_items=-1)
    with pytest.raises(ValidationError):
        PaginationMeta(page=1, limit=20, total_items=10, total_pages=-1)


def test_paginated_response_is_reusable_across_generic_item_models() -> None:
    class SampleItem(BaseModel):
        id: int
        label: str

    class SampleListResponse(PaginatedResponse[SampleItem]):
        pass

    payload = SampleListResponse.create(
        items=[SampleItem(id=1, label="A"), SampleItem(id=2, label="B")],
        page=1,
        limit=20,
        total_items=2,
    )

    assert isinstance(payload, SampleListResponse)
    assert json.loads(payload.model_dump_json()) == {
        "items": [
            {"id": 1, "label": "A"},
            {"id": 2, "label": "B"},
        ],
        "meta": {
            "page": 1,
            "limit": 20,
            "total_items": 2,
            "total_pages": 1,
        },
    }


def test_expense_list_response_reuses_expense_response_and_serializes_pagination_meta() -> None:
    expense_id = uuid.UUID("770e8400-e29b-41d4-a716-446655440099")
    group_id = uuid.UUID("880e8400-e29b-41d4-a716-446655440010")
    u1_id = uuid.UUID("550e8400-e29b-41d4-a716-446655440001")

    user_1 = User(
        id=u1_id,
        email="a@example.com",
        password_hash="secret-hash-1",
        full_name="Nguyễn Văn A",
    )
    category = Category(id=1, code="FOOD", name="Ăn uống")

    expense_orm = Expense(
        id=expense_id,
        group_id=group_id,
        paid_by_user_id=u1_id,
        created_by_user_id=u1_id,
        category_id=1,
        title="Ăn sáng phở bò",
        total_amount=Decimal("55000"),
        split_type="EQUAL",
        expense_date=datetime(2026, 11, 18, 7, 30, 0, tzinfo=timezone.utc),
    )
    expense_orm.paid_by = user_1
    expense_orm.category = category

    split_1 = ExpenseSplit(
        expense_id=expense_id,
        user_id=u1_id,
        amount=Decimal("55000.0"),
        percentage=None,
    )
    split_1.user = user_1
    expense_orm.splits = [split_1]

    response = ExpenseListResponse.from_orm_expenses(
        [expense_orm],
        page=1,
        limit=20,
        total_items=250,
    )

    assert isinstance(response, ExpenseListResponse)
    assert isinstance(response.items[0], ExpenseResponse)
    json_data = json.loads(response.model_dump_json())

    assert json_data == {
        "items": [
            {
                "id": "770e8400-e29b-41d4-a716-446655440099",
                "group_id": "880e8400-e29b-41d4-a716-446655440010",
                "title": "Ăn sáng phở bò",
                "total_amount": "55000.00",
                "split_type": "EQUAL",
                "paid_by": {
                    "id": "550e8400-e29b-41d4-a716-446655440001",
                    "full_name": "Nguyễn Văn A",
                },
                "category": {
                    "id": 1,
                    "name": "Ăn uống",
                },
                "splits": [
                    {
                        "user_id": "550e8400-e29b-41d4-a716-446655440001",
                        "full_name": "Nguyễn Văn A",
                        "amount": "55000.00",
                        "percentage": None,
                    }
                ],
                "expense_date": "2026-11-18T07:30:00Z",
            }
        ],
        "meta": {
            "page": 1,
            "limit": 20,
            "total_items": 250,
            "total_pages": 13,
        },
    }
    assert "secret-hash" not in json.dumps(json_data)


def test_expense_list_response_empty_items_and_json_schema() -> None:
    empty_response = ExpenseListResponse.from_orm_expenses(
        [],
        page=1,
        limit=20,
        total_items=0,
    )

    assert json.loads(empty_response.model_dump_json()) == {
        "items": [],
        "meta": {
            "page": 1,
            "limit": 20,
            "total_items": 0,
            "total_pages": 0,
        },
    }

    json_schema = ExpenseListResponse.model_json_schema()
    assert json_schema["title"] == "ExpenseListResponse"
    assert set(json_schema["properties"].keys()) == {"items", "meta"}
    assert "PaginationMeta" in json_schema["$defs"]
    assert "ExpenseResponse" in json_schema["$defs"]
