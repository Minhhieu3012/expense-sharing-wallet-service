import uuid
from collections.abc import Generator
from datetime import datetime, timezone
from decimal import Decimal
from unittest.mock import MagicMock

from fastapi.testclient import TestClient

from app.api.deps import get_current_user
from app.core.database import get_db
from app.core.redis import get_redis
from app.main import app
from app.models.category import Category
from app.models.expense import Expense, ExpenseSplit
from app.models.group import GroupMember
from app.models.user import User
from app.schemas.group import GroupRole


def _make_user(user_id: uuid.UUID, full_name: str = "Nguyễn Văn A") -> User:
    return User(
        id=user_id,
        email="member@example.com",
        password_hash="hashed",
        full_name=full_name,
    )


def test_post_expenses_requires_bearer_token_and_returns_401_without_auth() -> None:
    client = TestClient(app)
    group_id = uuid.uuid4()
    u1 = str(uuid.uuid4())

    res = client.post(
        f"/api/v1/groups/{group_id}/expenses",
        json={
            "title": "Ăn tối",
            "total_amount": "100000.00",
            "paid_by_user_id": u1,
            "category_id": 1,
            "expense_date": "2026-11-18T19:30:00Z",
            "split_type": "EQUAL",
            "splits": [{"user_id": u1}],
        },
    )

    assert res.status_code == 401
    assert res.json()["error"]["code"] == "UNAUTHORIZED"


def test_post_expenses_returns_201_created_and_invalidates_redis_cache() -> None:
    group_id = uuid.uuid4()
    u1, u2, u3 = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    current_user = _make_user(u1, "Nguyễn Văn A")

    fake_db = MagicMock()
    fake_db.scalar.side_effect = [
        GroupMember(group_id=group_id, user_id=u1, role=GroupRole.ADMIN.value),
        Category(id=1, code="FOOD", name="Ăn uống"),
    ]
    fake_db.execute.return_value.all.return_value = [
        (u1, "Nguyễn Văn A"),
        (u2, "Nguyễn Văn C"),
        (u3, "Trần Thị B"),
    ]
    fake_redis = MagicMock()

    def override_get_db() -> Generator[MagicMock, None, None]:
        yield fake_db

    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[get_redis] = lambda: fake_redis
    app.dependency_overrides[get_current_user] = lambda: current_user
    client = TestClient(app)

    try:
        res = client.post(
            f"/api/v1/groups/{group_id}/expenses",
            json={
                "title": "Ăn tối lẩu gà lá é",
                "total_amount": "300000.00",
                "paid_by_user_id": str(u1),
                "category_id": 1,
                "expense_date": "2026-11-18T19:30:00Z",
                "split_type": "EQUAL",
                "splits": [
                    {"user_id": str(u1)},
                    {"user_id": str(u2)},
                    {"user_id": str(u3)},
                ],
            },
        )
    finally:
        app.dependency_overrides.clear()

    assert res.status_code == 201
    body = res.json()
    uuid.UUID(body["id"])
    assert body["group_id"] == str(group_id)
    assert body["title"] == "Ăn tối lẩu gà lá é"
    assert body["total_amount"] == "300000.00"
    assert body["split_type"] == "EQUAL"
    assert body["paid_by"] == {"id": str(u1), "full_name": "Nguyễn Văn A"}
    assert body["category"] == {"id": 1, "name": "Ăn uống"}
    assert body["expense_date"] == "2026-11-18T19:30:00Z"
    assert body["splits"] == [
        {
            "user_id": str(u1),
            "full_name": "Nguyễn Văn A",
            "amount": "100000.00",
            "percentage": None,
        },
        {
            "user_id": str(u2),
            "full_name": "Nguyễn Văn C",
            "amount": "100000.00",
            "percentage": None,
        },
        {
            "user_id": str(u3),
            "full_name": "Trần Thị B",
            "amount": "100000.00",
            "percentage": None,
        },
    ]

    fake_redis.delete.assert_called_once_with(f"analytics:group:{group_id}:monthly:2026:11")


def test_post_expenses_returns_403_400_422_in_standard_error_envelope() -> None:
    group_id = uuid.uuid4()
    u1 = uuid.uuid4()
    current_user = _make_user(u1)

    fake_db = MagicMock()
    # Nhóm tồn tại nhưng u1 không phải thành viên -> 403
    fake_db.scalar.side_effect = [None, group_id]
    fake_redis = MagicMock()

    def override_get_db() -> Generator[MagicMock, None, None]:
        yield fake_db

    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[get_redis] = lambda: fake_redis
    app.dependency_overrides[get_current_user] = lambda: current_user
    client = TestClient(app)

    try:
        res_403 = client.post(
            f"/api/v1/groups/{group_id}/expenses",
            json={
                "title": "Ăn tối",
                "total_amount": "100000.00",
                "paid_by_user_id": str(u1),
                "category_id": 1,
                "expense_date": "2026-11-18T19:30:00Z",
                "split_type": "EQUAL",
                "splits": [{"user_id": str(u1)}],
            },
        )
        res_422 = client.post(
            f"/api/v1/groups/{group_id}/expenses",
            json={
                "title": "Ăn tối",
                "total_amount": 100.5,  # float bị cấm
                "paid_by_user_id": str(u1),
                "category_id": 1,
                "expense_date": "2026-11-18T19:30:00",  # thiếu UTC
                "split_type": "EQUAL",
                "splits": [{"user_id": str(u1)}],
            },
        )
    finally:
        app.dependency_overrides.clear()

    assert res_403.status_code == 403
    assert res_403.json()["error"]["code"] == "GROUP_ACCESS_DENIED"
    fake_redis.delete.assert_not_called()

    assert res_422.status_code == 422
    assert res_422.json()["error"]["code"] == "VALIDATION_ERROR"


def test_get_expenses_requires_bearer_token_and_returns_401_without_auth() -> None:
    client = TestClient(app)
    group_id = uuid.uuid4()

    res = client.get(f"/api/v1/groups/{group_id}/expenses")

    assert res.status_code == 401
    assert res.json()["error"]["code"] == "UNAUTHORIZED"


def test_get_expenses_returns_200_with_filters_pagination_and_nested_items() -> None:
    group_id = uuid.uuid4()
    u1_id, u2_id = uuid.uuid4(), uuid.uuid4()
    expense_id = uuid.uuid4()
    user_1 = _make_user(u1_id, "Nguyễn Văn A")
    user_2 = _make_user(u2_id, "Trần Thị B")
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

    fake_db = MagicMock()
    # Call 1: require_group_member -> GroupMember; Call 2: count -> 25
    fake_db.scalar.side_effect = [
        GroupMember(group_id=group_id, user_id=u1_id, role=GroupRole.ADMIN.value),
        25,
    ]
    fake_db.scalars.return_value.all.return_value = [expense_orm]

    def override_get_db() -> Generator[MagicMock, None, None]:
        yield fake_db

    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[get_current_user] = lambda: user_1
    client = TestClient(app)

    try:
        res = client.get(
            f"/api/v1/groups/{group_id}/expenses",
            params={
                "user_id": str(u1_id),
                "category_id": 1,
                "from_date": "2026-11-01T00:00:00Z",
                "to_date": "2026-11-30T23:59:59Z",
                "page": 2,
                "limit": 10,
            },
        )
        openapi_res = client.get("/openapi.json")
    finally:
        app.dependency_overrides.clear()

    assert res.status_code == 200
    assert res.json() == {
        "items": [
            {
                "id": str(expense_id),
                "group_id": str(group_id),
                "title": "Ăn tối lẩu gà lá é",
                "total_amount": "200000.00",
                "split_type": "EQUAL",
                "paid_by": {"id": str(u1_id), "full_name": "Nguyễn Văn A"},
                "category": {"id": 1, "name": "Ăn uống"},
                "splits": [
                    {
                        "user_id": str(u1_id),
                        "full_name": "Nguyễn Văn A",
                        "amount": "100000.00",
                        "percentage": None,
                    },
                    {
                        "user_id": str(u2_id),
                        "full_name": "Trần Thị B",
                        "amount": "100000.00",
                        "percentage": None,
                    },
                ],
                "expense_date": "2026-11-18T19:30:00Z",
            }
        ],
        "meta": {
            "page": 2,
            "limit": 10,
            "total_items": 25,
            "total_pages": 3,
        },
    }

    # Xác nhận OpenAPI/Swagger hiển thị đầy đủ 6 query parameters cùng mặc định và biên
    get_spec = openapi_res.json()["paths"]["/api/v1/groups/{group_id}/expenses"]["get"]
    query_params = {
        p["name"]: p for p in get_spec["parameters"] if p["in"] == "query"
    }
    assert set(query_params.keys()) == {
        "user_id",
        "category_id",
        "from_date",
        "to_date",
        "page",
        "limit",
    }
    assert query_params["page"]["schema"]["default"] == 1
    assert query_params["page"]["schema"]["minimum"] == 1
    assert query_params["limit"]["schema"]["default"] == 20
    assert query_params["limit"]["schema"]["minimum"] == 1
    assert query_params["limit"]["schema"]["maximum"] == 100


def test_get_expenses_validates_query_bounds_date_range_and_membership() -> None:
    group_id = uuid.uuid4()
    u1_id = uuid.uuid4()
    current_user = _make_user(u1_id)

    # 1. Non-member -> 403 GROUP_ACCESS_DENIED
    fake_db_403 = MagicMock()
    fake_db_403.scalar.side_effect = [None, group_id]

    def override_get_db_403() -> Generator[MagicMock, None, None]:
        yield fake_db_403

    app.dependency_overrides[get_db] = override_get_db_403
    app.dependency_overrides[get_current_user] = lambda: current_user
    client = TestClient(app)
    try:
        res_403 = client.get(f"/api/v1/groups/{group_id}/expenses")
    finally:
        app.dependency_overrides.clear()

    assert res_403.status_code == 403
    assert res_403.json()["error"]["code"] == "GROUP_ACCESS_DENIED"

    # 2. Member gọi với from_date > to_date -> 400 INVALID_DATE_RANGE
    #    và các query params sai biên -> 422 VALIDATION_ERROR
    fake_db_member = MagicMock()
    fake_db_member.scalar.return_value = GroupMember(
        group_id=group_id, user_id=u1_id, role=GroupRole.MEMBER.value
    )

    def override_get_db_member() -> Generator[MagicMock, None, None]:
        yield fake_db_member

    app.dependency_overrides[get_db] = override_get_db_member
    app.dependency_overrides[get_current_user] = lambda: current_user
    try:
        res_bad_dates = client.get(
            f"/api/v1/groups/{group_id}/expenses",
            params={
                "from_date": "2026-12-01T00:00:00Z",
                "to_date": "2026-11-01T00:00:00Z",
            },
        )
        res_page_0 = client.get(
            f"/api/v1/groups/{group_id}/expenses",
            params={"page": 0},
        )
        res_limit_0 = client.get(
            f"/api/v1/groups/{group_id}/expenses",
            params={"limit": 0},
        )
        res_limit_101 = client.get(
            f"/api/v1/groups/{group_id}/expenses",
            params={"limit": 101},
        )
        res_cat_0 = client.get(
            f"/api/v1/groups/{group_id}/expenses",
            params={"category_id": 0},
        )
        res_bad_uuid = client.get(
            f"/api/v1/groups/{group_id}/expenses",
            params={"user_id": "not-a-uuid"},
        )
        res_bad_date_fmt = client.get(
            f"/api/v1/groups/{group_id}/expenses",
            params={"from_date": "invalid-date"},
        )
    finally:
        app.dependency_overrides.clear()

    assert res_bad_dates.status_code == 400
    assert res_bad_dates.json()["error"]["code"] == "INVALID_DATE_RANGE"

    for bad_res in (
        res_page_0,
        res_limit_0,
        res_limit_101,
        res_cat_0,
        res_bad_uuid,
        res_bad_date_fmt,
    ):
        assert bad_res.status_code == 422
        assert bad_res.json()["error"]["code"] == "VALIDATION_ERROR"
