import uuid
from collections.abc import Generator
from unittest.mock import MagicMock

from fastapi.testclient import TestClient

from app.api.deps import get_current_user
from app.core.database import get_db
from app.core.redis import get_redis
from app.main import app
from app.models.category import Category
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

    fake_redis.delete.assert_called_once_with(f"analytics:group:{group_id}:2026-11")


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
