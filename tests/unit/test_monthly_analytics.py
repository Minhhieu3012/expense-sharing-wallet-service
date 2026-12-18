from decimal import Decimal
from unittest.mock import MagicMock
from uuid import UUID

import pytest
from fastapi.testclient import TestClient
from redis.exceptions import RedisError

from app.api.deps import get_current_user
from app.core.database import get_db
from app.core.redis import get_redis
from app.main import app
from app.models.group import GroupMember
from app.models.user import User

GROUP_ID, USER_ID = UUID(int=1), UUID(int=2)
URL = f"/api/v1/groups/{GROUP_ID}/analytics/monthly"


@pytest.fixture
def analytics_context(monkeypatch):
    db, cache = MagicMock(), MagicMock()
    monkeypatch.setitem(app.dependency_overrides, get_db, lambda: db)
    monkeypatch.setitem(app.dependency_overrides, get_redis, lambda: cache)
    monkeypatch.setitem(app.dependency_overrides, get_current_user, lambda: User(id=USER_ID))
    return TestClient(app), db, cache


def test_analytics_requires_bearer_authentication():
    response = TestClient(app).get(URL, params={"year": 2026, "month": 11})
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "UNAUTHORIZED"


@pytest.mark.parametrize("month", [0, 13, "invalid"])
def test_invalid_analytics_month_returns_standard_error_without_reading_cache(analytics_context, month):
    client, _, cache = analytics_context
    response = client.get(URL, params={"year": 2026, "month": month})
    assert response.status_code == 422
    error = response.json()["error"]
    assert error["code"] == "VALIDATION_ERROR"
    assert error["details"][0]["field"] == "query.month"
    cache.get.assert_not_called()


@pytest.mark.parametrize(
    ("group_exists", "status", "code"),
    [(True, 403, "GROUP_ACCESS_DENIED"), (False, 404, "GROUP_NOT_FOUND")],
)
def test_analytics_checks_membership_before_reading_a_cached_report(
    analytics_context, group_exists, status, code
):
    client, db, cache = analytics_context
    db.scalar.side_effect = [None, GROUP_ID if group_exists else None]
    cache.get.return_value = '{"total_amount":"123.45"}'
    response = client.get(URL, params={"year": 2026, "month": 11})
    assert response.status_code == status
    assert response.json()["error"]["code"] == code
    cache.get.assert_not_called()


def test_member_receives_the_cached_analytics_response(analytics_context):
    client, db, cache = analytics_context
    db.scalar.return_value = GroupMember(group_id=GROUP_ID, user_id=USER_ID)
    cache.get.return_value = (
        f'{{"group_id":"{GROUP_ID}","year":2026,"month":11,'
        '"total_amount":"0.00","total_expenses_count":0,"categories":[]}'
    )
    response = client.get(URL, params={"year": 2026, "month": 11})
    assert response.status_code == 200
    assert response.headers["X-Cache-Status"] == "HIT"
    assert response.json() == {
        "group_id": str(GROUP_ID), "year": 2026, "month": 11,
        "total_amount": "0.00", "total_expenses_count": 0, "categories": [],
    }
    db.execute.assert_not_called()


def test_member_receives_analytics_from_the_database_when_redis_is_down(analytics_context):
    client, db, cache = analytics_context
    db.scalar.return_value = GroupMember(group_id=GROUP_ID, user_id=USER_ID)
    db.execute.return_value.all.return_value = [(1, "Food", Decimal("12.30"), 2)]
    cache.get.side_effect = RedisError("Unavailable")
    cache.setex.side_effect = RedisError("Unavailable")
    response = client.get(URL, params={"year": 2026, "month": 11})
    assert response.status_code == 200
    assert response.headers["X-Cache-Status"] == "MISS"
    assert response.json()["total_amount"] == "12.30"
    assert response.json()["total_expenses_count"] == 2
    assert response.json()["categories"][0]["percentage"] == "100.00"
