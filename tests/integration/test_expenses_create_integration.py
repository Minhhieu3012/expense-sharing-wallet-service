import os
import subprocess
import sys
import uuid
from collections.abc import Generator
from decimal import Decimal
from typing import Any
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, delete, select
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import settings
from app.core.database import get_db
from app.core.redis import redis_client
from app.main import app
from app.models import (
    Category,
    Expense,
    ExpenseSplit,
    Group,
    GroupMember,
    Settlement,
    User,
    Wallet,
)
from app.services.expense_service import build_monthly_analytics_cache_key

TEST_EMAIL_DOMAIN = "@expense-create-test.example.com"


def _cleanup_test_data(engine: Engine) -> None:
    """Dọn sạch dữ liệu test theo đúng thứ tự khóa ngoại ON DELETE RESTRICT."""
    with Session(engine) as session:
        user_ids = list(
            session.scalars(
                select(User.id).where(User.email.like(f"%{TEST_EMAIL_DOMAIN}"))
            ).all()
        )
        if not user_ids:
            return

        group_ids = list(
            session.scalars(
                select(Group.id).where(Group.created_by.in_(user_ids))
            ).all()
        )

        if group_ids:
            expense_ids = list(
                session.scalars(
                    select(Expense.id).where(Expense.group_id.in_(group_ids))
                ).all()
            )
            if expense_ids:
                session.execute(
                    delete(ExpenseSplit).where(ExpenseSplit.expense_id.in_(expense_ids))
                )
                session.execute(delete(Expense).where(Expense.id.in_(expense_ids)))

            session.execute(
                delete(Settlement).where(Settlement.group_id.in_(group_ids))
            )
            session.execute(
                delete(GroupMember).where(GroupMember.group_id.in_(group_ids))
            )
            session.execute(delete(Group).where(Group.id.in_(group_ids)))

        session.execute(delete(GroupMember).where(GroupMember.user_id.in_(user_ids)))
        session.execute(delete(Wallet).where(Wallet.user_id.in_(user_ids)))
        session.execute(delete(User).where(User.id.in_(user_ids)))
        session.commit()


def _assert_error_envelope(
    response: Any,
    *,
    expected_status: int,
    expected_code: str,
) -> dict[str, Any]:
    assert response.status_code == expected_status
    assert response.headers["content-type"].startswith("application/json")
    body = response.json()
    assert set(body.keys()) == {"error"}
    assert set(body["error"].keys()) == {"code", "message", "details"}
    assert body["error"]["code"] == expected_code
    return body["error"]


@pytest.fixture(scope="module")
def migrated_test_engine() -> Generator[Engine, None, None]:
    """Đảm bảo expense_test_db đã chạy đủ migrations (bao gồm 5 danh mục mặc định)."""
    env = os.environ.copy()
    env["ALEMBIC_DATABASE_URL"] = settings.TEST_DATABASE_URL

    subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        check=True,
        env=env,
    )

    engine = create_engine(settings.TEST_DATABASE_URL, pool_pre_ping=True)
    yield engine
    engine.dispose()


@pytest.fixture()
def expense_test_env(
    migrated_test_engine: Engine,
) -> Generator[tuple[TestClient, Engine, list[str]], None, None]:
    """Ghi đè get_db sang expense_test_db và tự dọn sạch DB + Redis keys sau mỗi test."""
    _cleanup_test_data(migrated_test_engine)
    redis_keys_to_cleanup: list[str] = []

    test_session_local = sessionmaker(
        bind=migrated_test_engine,
        autocommit=False,
        autoflush=False,
        expire_on_commit=False,
    )

    def override_get_db() -> Generator[Session, None, None]:
        db = test_session_local()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = override_get_db
    with TestClient(app) as client:
        try:
            yield client, migrated_test_engine, redis_keys_to_cleanup
        finally:
            app.dependency_overrides.clear()
            if redis_keys_to_cleanup:
                redis_client.delete(*redis_keys_to_cleanup)
            _cleanup_test_data(migrated_test_engine)


def _register_and_login(
    client: TestClient,
    *,
    prefix: str,
    full_name: str,
    password: str = "StrongPassword@123",
) -> dict[str, Any]:
    email = f"{prefix}{TEST_EMAIL_DOMAIN}"
    reg_res = client.post(
        "/api/v1/auth/register",
        json={"email": email, "password": password, "full_name": full_name},
    )
    assert reg_res.status_code == 201
    user_id = reg_res.json()["user"]["id"]

    login_res = client.post(
        "/api/v1/auth/login",
        json={"email": email, "password": password},
    )
    assert login_res.status_code == 200
    token = login_res.json()["access_token"]
    return {
        "id": user_id,
        "email": email,
        "full_name": full_name,
        "headers": {"Authorization": f"Bearer {token}"},
    }


def _setup_group_with_members(
    client: TestClient,
    *,
    prefix: str,
) -> tuple[str, dict[str, Any], dict[str, Any], dict[str, Any]]:
    alice = _register_and_login(client, prefix=f"{prefix}.alice", full_name="Nguyễn Văn A")
    bob = _register_and_login(client, prefix=f"{prefix}.bob", full_name="Trần Thị B")
    charlie = _register_and_login(client, prefix=f"{prefix}.charlie", full_name="Lê Văn C")

    group_res = client.post(
        "/api/v1/groups",
        json={"name": f"Nhóm kiểm thử {prefix}", "currency": "VND"},
        headers=alice["headers"],
    )
    assert group_res.status_code == 201
    group_id = group_res.json()["id"]

    for member in (bob, charlie):
        add_res = client.post(
            f"/api/v1/groups/{group_id}/members",
            json={"email": member["email"]},
            headers=alice["headers"],
        )
        assert add_res.status_code == 201

    return group_id, alice, bob, charlie


def _get_food_category_id(engine: Engine) -> int:
    with Session(engine) as session:
        category_id = session.scalar(select(Category.id).where(Category.code == "FOOD"))
        assert category_id is not None
        return category_id


# ============================================================================
# NHÓM 1: TẠO THÀNH CÔNG CẢ 3 CHẾ ĐỘ EQUAL, EXACT, PERCENTAGE + ĐỐI CHIẾU DB
# ============================================================================


def test_create_expense_equal_exact_and_percentage_persist_accurately_in_postgres(
    expense_test_env: tuple[TestClient, Engine, list[str]],
) -> None:
    client, engine, redis_keys = expense_test_env
    group_id, alice, bob, charlie = _setup_group_with_members(client, prefix="modes")
    food_cat_id = _get_food_category_id(engine)
    redis_keys.append(build_monthly_analytics_cache_key(uuid.UUID(group_id), 2026, 11))

    # 1. Chế độ EQUAL (100000.00 / 3, bob là người tạo -> bob nhận 33333.34 theo BR-02)
    res_equal = client.post(
        f"/api/v1/groups/{group_id}/expenses",
        headers=bob["headers"],
        json={
            "title": "Ăn tối lẩu gà lá é",
            "total_amount": "100000.00",
            "paid_by_user_id": alice["id"],
            "category_id": food_cat_id,
            "expense_date": "2026-11-18T19:30:00Z",
            "split_type": "EQUAL",
            "splits": [
                {"user_id": alice["id"]},
                {"user_id": bob["id"]},
                {"user_id": charlie["id"]},
            ],
        },
    )
    assert res_equal.status_code == 201
    equal_body = res_equal.json()
    assert equal_body["group_id"] == group_id
    assert equal_body["total_amount"] == "100000.00"
    assert equal_body["split_type"] == "EQUAL"
    assert equal_body["paid_by"] == {"id": alice["id"], "full_name": "Nguyễn Văn A"}
    assert equal_body["category"] == {"id": food_cat_id, "name": "Ăn uống"}
    assert equal_body["expense_date"] == "2026-11-18T19:30:00Z"
    assert equal_body["splits"] == [
        {
            "user_id": alice["id"],
            "full_name": "Nguyễn Văn A",
            "amount": "33333.33",
            "percentage": None,
        },
        {
            "user_id": bob["id"],
            "full_name": "Trần Thị B",
            "amount": "33333.34",
            "percentage": None,
        },
        {
            "user_id": charlie["id"],
            "full_name": "Lê Văn C",
            "amount": "33333.33",
            "percentage": None,
        },
    ]

    # 2. Chế độ EXACT (200000.00 -> alice 120000.00, bob 80000.00)
    res_exact = client.post(
        f"/api/v1/groups/{group_id}/expenses",
        headers=alice["headers"],
        json={
            "title": "Vé xe khách",
            "total_amount": "200000.00",
            "paid_by_user_id": alice["id"],
            "category_id": food_cat_id,
            "expense_date": "2026-11-18T20:00:00Z",
            "split_type": "EXACT",
            "splits": [
                {"user_id": alice["id"], "amount": "120000.00"},
                {"user_id": bob["id"], "amount": "80000.00"},
            ],
        },
    )
    assert res_exact.status_code == 201
    exact_body = res_exact.json()
    assert exact_body["split_type"] == "EXACT"
    assert exact_body["splits"] == [
        {
            "user_id": alice["id"],
            "full_name": "Nguyễn Văn A",
            "amount": "120000.00",
            "percentage": None,
        },
        {
            "user_id": bob["id"],
            "full_name": "Trần Thị B",
            "amount": "80000.00",
            "percentage": None,
        },
    ]

    # 3. Chế độ PERCENTAGE (100.01 chia 50% / 50%, charlie là người tạo -> charlie nhận 50.01)
    res_pct = client.post(
        f"/api/v1/groups/{group_id}/expenses",
        headers=charlie["headers"],
        json={
            "title": "Cà phê sáng",
            "total_amount": "100.01",
            "paid_by_user_id": alice["id"],
            "category_id": food_cat_id,
            "expense_date": "2026-11-19T01:00:00+07:00",  # -> 2026-11-18T18:00:00Z
            "split_type": "PERCENTAGE",
            "splits": [
                {"user_id": alice["id"], "percentage": "50.00"},
                {"user_id": charlie["id"], "percentage": "50.00"},
            ],
        },
    )
    assert res_pct.status_code == 201
    pct_body = res_pct.json()
    assert pct_body["split_type"] == "PERCENTAGE"
    assert pct_body["expense_date"] == "2026-11-18T18:00:00Z"
    assert pct_body["splits"] == [
        {
            "user_id": alice["id"],
            "full_name": "Nguyễn Văn A",
            "amount": "50.00",
            "percentage": "50.00",
        },
        {
            "user_id": charlie["id"],
            "full_name": "Lê Văn C",
            "amount": "50.01",
            "percentage": "50.00",
        },
    ]

    # Đối chiếu trực tiếp toàn bộ bản ghi trong PostgreSQL
    with Session(engine) as session:
        equal_expense = session.get(Expense, uuid.UUID(equal_body["id"]))
        assert equal_expense is not None
        assert equal_expense.total_amount == Decimal("100000.00")
        assert equal_expense.created_by_user_id == uuid.UUID(bob["id"])
        assert equal_expense.paid_by_user_id == uuid.UUID(alice["id"])
        equal_splits = session.scalars(
            select(ExpenseSplit).where(ExpenseSplit.expense_id == equal_expense.id)
        ).all()
        assert {str(s.user_id): s.amount for s in equal_splits} == {
            alice["id"]: Decimal("33333.33"),
            bob["id"]: Decimal("33333.34"),
            charlie["id"]: Decimal("33333.33"),
        }

        exact_splits = session.scalars(
            select(ExpenseSplit).where(
                ExpenseSplit.expense_id == uuid.UUID(exact_body["id"])
            )
        ).all()
        assert {str(s.user_id): (s.amount, s.percentage) for s in exact_splits} == {
            alice["id"]: (Decimal("120000.00"), None),
            bob["id"]: (Decimal("80000.00"), None),
        }

        pct_splits = session.scalars(
            select(ExpenseSplit).where(
                ExpenseSplit.expense_id == uuid.UUID(pct_body["id"])
            )
        ).all()
        assert {str(s.user_id): (s.amount, s.percentage) for s in pct_splits} == {
            alice["id"]: (Decimal("50.00"), Decimal("50.00")),
            charlie["id"]: (Decimal("50.01"), Decimal("50.00")),
        }


# ============================================================================
# NHÓM 2: CÁC CA LỖI (403, 400, 404, 422)
# ============================================================================


def test_create_expense_error_scenarios_403_400_404_422(
    expense_test_env: tuple[TestClient, Engine, list[str]],
) -> None:
    client, engine, _redis_keys = expense_test_env
    group_id, alice, bob, _charlie = _setup_group_with_members(client, prefix="errs")
    outsider = _register_and_login(client, prefix="errs.outsider", full_name="Người Ngoài")
    food_cat_id = _get_food_category_id(engine)

    # 1. User ngoài nhóm gọi API -> 403 GROUP_ACCESS_DENIED
    res_403 = client.post(
        f"/api/v1/groups/{group_id}/expenses",
        headers=outsider["headers"],
        json={
            "title": "Khoản chi trái phép",
            "total_amount": "100000.00",
            "paid_by_user_id": alice["id"],
            "category_id": food_cat_id,
            "expense_date": "2026-11-18T19:30:00Z",
            "split_type": "EQUAL",
            "splits": [{"user_id": alice["id"]}],
        },
    )
    _assert_error_envelope(res_403, expected_status=403, expected_code="GROUP_ACCESS_DENIED")

    # 2. paid_by_user_id không thuộc nhóm -> 400 USERS_NOT_IN_GROUP
    res_bad_payer = client.post(
        f"/api/v1/groups/{group_id}/expenses",
        headers=alice["headers"],
        json={
            "title": "Người trả ngoài nhóm",
            "total_amount": "100000.00",
            "paid_by_user_id": outsider["id"],
            "category_id": food_cat_id,
            "expense_date": "2026-11-18T19:30:00Z",
            "split_type": "EQUAL",
            "splits": [{"user_id": alice["id"]}],
        },
    )
    _assert_error_envelope(res_bad_payer, expected_status=400, expected_code="USERS_NOT_IN_GROUP")

    # 3. Người trong splits không thuộc nhóm -> 400 USERS_NOT_IN_GROUP
    res_bad_split_user = client.post(
        f"/api/v1/groups/{group_id}/expenses",
        headers=alice["headers"],
        json={
            "title": "Người chia ngoài nhóm",
            "total_amount": "100000.00",
            "paid_by_user_id": alice["id"],
            "category_id": food_cat_id,
            "expense_date": "2026-11-18T19:30:00Z",
            "split_type": "EQUAL",
            "splits": [{"user_id": alice["id"]}, {"user_id": outsider["id"]}],
        },
    )
    _assert_error_envelope(
        res_bad_split_user, expected_status=400, expected_code="USERS_NOT_IN_GROUP"
    )

    # 4. category_id không tồn tại -> 404 CATEGORY_NOT_FOUND
    res_404_cat = client.post(
        f"/api/v1/groups/{group_id}/expenses",
        headers=alice["headers"],
        json={
            "title": "Sai danh mục",
            "total_amount": "100000.00",
            "paid_by_user_id": alice["id"],
            "category_id": 999999,
            "expense_date": "2026-11-18T19:30:00Z",
            "split_type": "EQUAL",
            "splits": [{"user_id": alice["id"]}],
        },
    )
    _assert_error_envelope(res_404_cat, expected_status=404, expected_code="CATEGORY_NOT_FOUND")

    # 5. Sai tổng chia EXACT -> 400 INVALID_EXACT_SPLIT_TOTAL
    res_bad_exact = client.post(
        f"/api/v1/groups/{group_id}/expenses",
        headers=alice["headers"],
        json={
            "title": "Sai tổng EXACT",
            "total_amount": "100000.00",
            "paid_by_user_id": alice["id"],
            "category_id": food_cat_id,
            "expense_date": "2026-11-18T19:30:00Z",
            "split_type": "EXACT",
            "splits": [
                {"user_id": alice["id"], "amount": "50000.00"},
                {"user_id": bob["id"], "amount": "49999.99"},
            ],
        },
    )
    _assert_error_envelope(
        res_bad_exact, expected_status=400, expected_code="INVALID_EXACT_SPLIT_TOTAL"
    )

    # 6. Sai tổng chia PERCENTAGE -> 400 INVALID_PERCENTAGE_SPLIT_TOTAL
    res_bad_pct = client.post(
        f"/api/v1/groups/{group_id}/expenses",
        headers=alice["headers"],
        json={
            "title": "Sai tổng PERCENTAGE",
            "total_amount": "100000.00",
            "paid_by_user_id": alice["id"],
            "category_id": food_cat_id,
            "expense_date": "2026-11-18T19:30:00Z",
            "split_type": "PERCENTAGE",
            "splits": [
                {"user_id": alice["id"], "percentage": "60.00"},
                {"user_id": bob["id"], "percentage": "40.01"},
            ],
        },
    )
    _assert_error_envelope(
        res_bad_pct, expected_status=400, expected_code="INVALID_PERCENTAGE_SPLIT_TOTAL"
    )

    # 7. Số tiền không dương (<= 0.00) -> 422 VALIDATION_ERROR
    for bad_total in ("0.00", "-10000.00"):
        res_422 = client.post(
            f"/api/v1/groups/{group_id}/expenses",
            headers=alice["headers"],
            json={
                "title": "Số tiền không dương",
                "total_amount": bad_total,
                "paid_by_user_id": alice["id"],
                "category_id": food_cat_id,
                "expense_date": "2026-11-18T19:30:00Z",
                "split_type": "EQUAL",
                "splits": [{"user_id": alice["id"]}],
            },
        )
        _assert_error_envelope(res_422, expected_status=422, expected_code="VALIDATION_ERROR")

    # Đảm bảo không có bất kỳ bản ghi expenses nào bị lưu sót vào PostgreSQL
    with Session(engine) as session:
        count = session.scalars(
            select(Expense).where(Expense.group_id == uuid.UUID(group_id))
        ).all()
        assert count == []


# ============================================================================
# NHÓM 3: KIỂM CHỨNG ROLLBACK TRANSACTION & CACHE INVALIDATION TRÊN REDIS THẬT
# ============================================================================


def test_create_expense_rolls_back_expense_and_preserves_cache_when_splits_insert_fails(
    expense_test_env: tuple[TestClient, Engine, list[str]],
) -> None:
    client, engine, redis_keys = expense_test_env
    group_id, alice, bob, _charlie = _setup_group_with_members(client, prefix="rb")
    food_cat_id = _get_food_category_id(engine)

    cache_key = build_monthly_analytics_cache_key(uuid.UUID(group_id), 2026, 11)
    redis_keys.append(cache_key)
    redis_client.set(cache_key, '{"total_spent":"500000.00"}', ex=900)
    assert redis_client.get(cache_key) is not None

    # Giả lập lỗi ngay khi tạo bản ghi ExpenseSplit SAU KHI Expense đã db.flush() xuống PostgreSQL
    no_raise_client = TestClient(app, raise_server_exceptions=False)
    with patch(
        "app.services.expense_service.ExpenseSplit",
        side_effect=RuntimeError("Simulated expense_splits insert crash"),
    ):
        response = no_raise_client.post(
            f"/api/v1/groups/{group_id}/expenses",
            headers=alice["headers"],
            json={
                "title": "Khoản chi lỗi rollback",
                "total_amount": "100000.00",
                "paid_by_user_id": alice["id"],
                "category_id": food_cat_id,
                "expense_date": "2026-11-18T19:30:00Z",
                "split_type": "EQUAL",
                "splits": [{"user_id": alice["id"]}, {"user_id": bob["id"]}],
            },
        )

    _assert_error_envelope(
        response,
        expected_status=500,
        expected_code="INTERNAL_SERVER_ERROR",
    )
    assert "Simulated expense_splits insert crash" not in response.text

    # Xác minh PostgreSQL đã rollback hoàn toàn bản ghi expenses & expense_splits
    with Session(engine) as session:
        expenses = session.scalars(
            select(Expense).where(Expense.group_id == uuid.UUID(group_id))
        ).all()
        assert expenses == []

    # Vì transaction thất bại, cache trên Redis không được phép bị xóa
    assert redis_client.get(cache_key) == '{"total_spent":"500000.00"}'


def test_create_expense_invalidates_real_redis_analytics_key_immediately_after_commit(
    expense_test_env: tuple[TestClient, Engine, list[str]],
) -> None:
    client, engine, redis_keys = expense_test_env
    group_id, alice, bob, _charlie = _setup_group_with_members(client, prefix="cache")
    food_cat_id = _get_food_category_id(engine)
    title = "Bữa tối kiểm chứng Redis invalidation"

    target_key = build_monthly_analytics_cache_key(uuid.UUID(group_id), 2026, 11)
    unrelated_key = build_monthly_analytics_cache_key(uuid.UUID(group_id), 2026, 10)
    other_group_key = build_monthly_analytics_cache_key(uuid.uuid4(), 2026, 11)
    redis_keys.extend([target_key, unrelated_key, other_group_key])

    redis_client.set(target_key, '{"period":"2026-11","total_spent":"999999.00"}', ex=900)
    redis_client.set(unrelated_key, '{"period":"2026-10","total_spent":"111111.00"}', ex=900)
    redis_client.set(other_group_key, '{"period":"2026-11","total_spent":"222222.00"}', ex=900)

    delete_from_redis = redis_client.delete

    def check_commit_then_delete(key: str) -> int:
        # Session độc lập chỉ nhìn thấy khoản chi và các phần chia sau khi commit.
        with Session(engine) as db:
            expense = db.scalar(
                select(Expense).where(Expense.group_id == uuid.UUID(group_id), Expense.title == title)
            )
            assert expense is not None
            assert expense.total_amount == Decimal("250000.00")
            assert len(expense.splits) == 2
        return delete_from_redis(key)

    with patch.object(redis_client, "delete", side_effect=check_commit_then_delete) as delete:
        response = client.post(
            f"/api/v1/groups/{group_id}/expenses",
            headers=alice["headers"],
            json={
                "title": title,
                "total_amount": "250000.00",
                "paid_by_user_id": alice["id"],
                "category_id": food_cat_id,
                "expense_date": "2026-11-20T12:00:00Z",
                "split_type": "EQUAL",
                "splits": [{"user_id": alice["id"]}, {"user_id": bob["id"]}],
            },
        )
        delete.assert_called_once_with(target_key)
    assert response.status_code == 201

    assert redis_client.get(target_key) is None
    assert redis_client.get(unrelated_key) == '{"period":"2026-10","total_spent":"111111.00"}'
    assert redis_client.get(other_group_key) == '{"period":"2026-11","total_spent":"222222.00"}'


def test_monthly_analytics_cache_is_private_and_updates_after_an_expense(
    expense_test_env: tuple[TestClient, Engine, list[str]],
) -> None:
    client, engine, redis_keys = expense_test_env
    group_id, alice, bob, _ = _setup_group_with_members(client, prefix="analytics")
    outsider = _register_and_login(client, prefix="analytics.outsider", full_name="Outside User")
    food_id = _get_food_category_id(engine)
    with Session(engine) as db:
        transport_id = db.scalar(select(Category.id).where(Category.code == "TRANSPORT"))
    assert transport_id is not None

    url = f"/api/v1/groups/{group_id}/analytics/monthly"
    params = {"year": 2026, "month": 11}
    headers = alice["headers"]
    cache_key = build_monthly_analytics_cache_key(uuid.UUID(group_id), 2026, 11)
    redis_keys.append(cache_key)

    def add_expense(category_id: int, amount: str, expense_date: str) -> None:
        created = client.post(
            f"/api/v1/groups/{group_id}/expenses",
            headers=headers,
            json={
                "title": "Monthly analytics test",
                "total_amount": amount,
                "paid_by_user_id": alice["id"],
                "category_id": category_id,
                "expense_date": expense_date,
                "split_type": "EQUAL",
                "splits": [{"user_id": bob["id"]}],
            },
        )
        assert created.status_code == 201, created.text

    empty = client.get(url, headers=headers, params=params)
    assert empty.status_code == 200, empty.text
    assert empty.json() == {
        "group_id": group_id, "year": 2026, "month": 11,
        "total_amount": "0.00", "total_expenses_count": 0, "categories": [],
    }
    empty_hit = client.get(url, headers=headers, params=params)
    assert empty_hit.status_code == 200, empty_hit.text
    assert empty_hit.headers["X-Cache-Status"] == "HIT"
    assert empty_hit.json() == empty.json()

    redis_keys.append(build_monthly_analytics_cache_key(uuid.UUID(group_id), 9999, 12))
    last_supported_month = client.get(url, headers=headers, params={"year": 9999, "month": 12})
    assert last_supported_month.status_code == 200, last_supported_month.text
    assert last_supported_month.json()["categories"] == []
    add_expense(food_id, "20.00", "2026-10-31T23:59:59Z")
    add_expense(food_id, "1.00", "2026-11-01T00:00:00Z")
    add_expense(transport_id, "2.00", "2026-11-30T23:59:59Z")
    add_expense(food_id, "40.00", "2026-12-01T00:00:00Z")
    report = client.get(url, headers=headers, params=params)
    assert report.status_code == 200, report.text
    assert report.headers["X-Cache-Status"] == "MISS"
    assert report.json() == {
        "group_id": group_id, "year": 2026, "month": 11,
        "total_amount": "3.00", "total_expenses_count": 2,
        "categories": [
            {"category_id": food_id, "category_name": "Ăn uống", "amount": "1.00",
             "expense_count": 1, "percentage": "33.33"},
            {"category_id": transport_id, "category_name": "Di chuyển", "amount": "2.00",
             "expense_count": 1, "percentage": "66.67"},
        ],
    }
    assert 0 < redis_client.ttl(cache_key) <= 900
    denied = client.get(url, headers=outsider["headers"], params=params)
    _assert_error_envelope(denied, expected_status=403, expected_code="GROUP_ACCESS_DENIED")
    assert "X-Cache-Status" not in denied.headers
    hit = client.get(url, headers=bob["headers"], params=params)
    assert hit.status_code == 200, hit.text
    assert hit.headers["X-Cache-Status"] == "HIT"
    assert hit.json() == report.json()

    add_expense(food_id, "1.00", "2026-11-10T12:00:00Z")
    assert redis_client.get(cache_key) is None
    updated = client.get(url, headers=headers, params=params)
    assert updated.status_code == 200, updated.text
    assert updated.headers["X-Cache-Status"] == "MISS"
    assert updated.json()["total_amount"] == "4.00"
    assert updated.json()["total_expenses_count"] == 3
    assert updated.json()["categories"][0]["expense_count"] == 2
