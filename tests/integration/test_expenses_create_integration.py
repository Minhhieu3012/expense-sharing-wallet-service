import csv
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
from sqlalchemy import create_engine, delete, event, select
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import settings
from app.core import database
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
from cli.expense_csv import REQUIRED_COLUMNS
from cli.import_expenses import main as import_expenses_cli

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


def test_csv_import_cli_rolls_back_each_failed_row_and_invalidates_only_committed_months(
    expense_test_env, tmp_path, monkeypatch, capsys,
) -> None:
    client, engine, redis_keys = expense_test_env
    group, payer, member, _ = _setup_group_with_members(client, prefix="csv")
    outsider = _register_and_login(client, prefix="csv.outsider", full_name="Ngoài nhóm")
    payer_email = payer["email"]
    member_email = member["email"]
    month_keys = {
        month: build_monthly_analytics_cache_key(uuid.UUID(group), 2026, month)
        for month in (10, 11, 12)
    }
    redis_keys.extend(month_keys.values())
    for key in month_keys.values():
        redis_client.set(key, "cached", ex=900)

    path = tmp_path / "expenses.csv"
    with path.open("w", encoding="utf-8", newline="") as source:
        writer = csv.writer(source)
        writer.writerow(REQUIRED_COLUMNS)
        writer.writerows([
            (group, "First", "12.01", payer_email, "FOOD", "2026-10-08", "EQUAL", f"{payer_email};{member_email}"),
            (group, "Bad decimal", "nope", payer_email, "FOOD", "2026-12-08", "EQUAL", payer_email),
            (group, "Bad split insert", "12.00", payer_email, "FOOD", "2026-12-08", "EQUAL", payer_email),
            (group, "Non-member", "12.00", payer_email, "FOOD", "2026-12-08", "EQUAL", outsider["email"]),
            (group, "Unknown category", "12.00", payer_email, "BAD_CODE", "2026-12-08", "EQUAL", payer_email),
            (group, "Bad total", "12.00", payer_email, "FOOD", "2026-12-08", "EXACT", f"{payer_email}:11.00"),
            (group, "Bad email", "12.00", "not-an-email", "FOOD", "2026-12-08", "EQUAL", payer_email),
            (group, "Unknown email", "12.00", payer_email, "FOOD", "2026-12-08", "EQUAL", "missing@example.com"),
            (group, "Bad percentage", "12.00", payer_email, "FOOD", "2026-12-08", "PERCENTAGE", f"{payer_email}:90.00"),
            (group, "Last", "12.00", payer_email, "FOOD", "2026-11-08", "PERCENTAGE", f"{payer_email}:25.00;{member_email}:75.00"),
        ])

    def reject_one_split(mapper, connection, target):
        title = connection.scalar(select(Expense.title).where(Expense.id == target.expense_id))
        if title == "Bad split insert":
            target.amount = Decimal("-1.00")

    monkeypatch.setattr(database, "SessionLocal", sessionmaker(bind=engine))
    event.listen(ExpenseSplit, "before_insert", reject_one_split)
    try:
        assert import_expenses_cli([str(path), "--dry-run"]) == 1
        dry_output = capsys.readouterr().out
        assert "Tổng số dòng đọc: 10" in dry_output
        assert "Số dòng thành công: 3" in dry_output
        with Session(engine) as session:
            assert not session.scalars(select(Expense.id).where(Expense.group_id == uuid.UUID(group))).all()
        assert redis_client.exists(*month_keys.values()) == 3

        assert import_expenses_cli([str(path)]) == 1
    finally:
        event.remove(ExpenseSplit, "before_insert", reject_one_split)

    output = capsys.readouterr().out
    assert "Tổng số dòng đọc: 10" in output
    assert "Số dòng thành công: 2" in output
    assert "Số dòng thất bại: 8" in output
    assert all(f"Dòng {line}:" in output for line in range(3, 11))
    assert "Dòng 4: Vi phạm ràng buộc PostgreSQL" in output
    assert "Dòng 6: Không tìm thấy danh mục BAD_CODE." in output
    assert "Dòng 8: paid_by_email must contain a valid email address." in output
    assert "Dòng 9: Không tìm thấy người dùng: missing@example.com." in output
    with Session(engine) as session:
        expenses = {item.title: item for item in session.scalars(
            select(Expense).where(Expense.group_id == uuid.UUID(group))
        )}
        assert set(expenses) == {"First", "Last"}
        for item, payer_amount in ((expenses["First"], "6.01"), (expenses["Last"], "3.00")):
            assert item.created_by_user_id == item.paid_by_user_id == uuid.UUID(payer["id"])
            assert sum(split.amount for split in item.splits) == item.total_amount
            assert {split.user_id: split.amount for split in item.splits}[item.paid_by_user_id] == Decimal(payer_amount)
    assert redis_client.exists(month_keys[10], month_keys[11]) == 0
    assert redis_client.get(month_keys[12]) == "cached"


def test_csv_import_cli_persists_all_three_modes(expense_test_env, tmp_path, monkeypatch, capsys):
    client, engine, redis_keys = expense_test_env
    group, payer, member, _ = _setup_group_with_members(client, prefix="csv-success")
    group_id = uuid.UUID(group)
    payer_id = uuid.UUID(payer["id"])
    member_id = uuid.UUID(member["id"])
    payer_email, member_email = payer["email"], member["email"]
    key = build_monthly_analytics_cache_key(group_id, 2026, 12)
    redis_keys.append(key)
    redis_client.set(key, "cached", ex=900)

    path = tmp_path / "all-modes.csv"
    with path.open("w", encoding="utf-8", newline="") as source:
        writer = csv.writer(source)
        writer.writerow(REQUIRED_COLUMNS)
        for mode, detail in (
            ("EQUAL", f"{payer_email};{member_email}"),
            ("EXACT", f"{payer_email}:8.00;{member_email}:12.00"),
            ("PERCENTAGE", f"{payer_email}:30.00;{member_email}:70.00"),
        ):
            writer.writerow([group, mode, "20.00", payer_email, "FOOD", "2026-12-01", mode, detail])

    monkeypatch.setattr(database, "SessionLocal", sessionmaker(bind=engine))
    assert import_expenses_cli([str(path)]) == 0
    output = capsys.readouterr().out
    assert "Tổng số dòng đọc: 3" in output
    assert "Số dòng thành công: 3" in output
    assert "Số dòng thất bại: 0" in output
    with Session(engine) as session:
        expenses = {row.split_type: row for row in session.scalars(
            select(Expense).where(Expense.group_id == group_id)
        )}
        assert set(expenses) == {"EQUAL", "EXACT", "PERCENTAGE"}
        for mode, payer_share, member_share in (
            ("EQUAL", "10.00", "10.00"),
            ("EXACT", "8.00", "12.00"),
            ("PERCENTAGE", "6.00", "14.00"),
        ):
            expense = expenses[mode]
            assert expense.paid_by_user_id == payer_id
            assert sum(split.amount for split in expense.splits) == expense.total_amount == Decimal("20.00")
            assert {split.user_id: split.amount for split in expense.splits} == {
                payer_id: Decimal(payer_share), member_id: Decimal(member_share),
            }
        assert {split.user_id: split.percentage for split in expenses["PERCENTAGE"].splits} == {
            payer_id: Decimal("30.00"), member_id: Decimal("70.00"),
        }
    assert not redis_client.exists(key)


@pytest.mark.parametrize("bad_header", [True, False], ids=["bad-header", "missing-file"])
def test_csv_import_cli_reports_file_errors_without_writes(
    expense_test_env, tmp_path, monkeypatch, capsys, bad_header,
):
    _, engine, redis_keys = expense_test_env
    group_id = uuid.uuid4()
    key = build_monthly_analytics_cache_key(group_id, 2026, 12)
    redis_keys.append(key)
    redis_client.set(key, "cached", ex=900)
    path = tmp_path / "unreadable.csv"
    if bad_header:
        path.write_text("title,total_amount\nLunch,12.00\n", encoding="utf-8")

    with Session(engine) as session:
        expenses_before = set(session.scalars(select(Expense.id)))
    monkeypatch.setattr(database, "SessionLocal", sessionmaker(bind=engine))
    assert import_expenses_cli([str(path)]) == 1

    output = capsys.readouterr().out
    assert "Tổng số dòng đọc: 0" in output and "Số dòng thành công: 0" in output
    assert "Lỗi tệp CSV:" in output and "unreadable.csv" in output
    if bad_header:
        assert "Missing required columns: group_id" in output
    with Session(engine) as session:
        assert set(session.scalars(select(Expense.id))) == expenses_before
    assert redis_client.get(key) == "cached"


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


@pytest.fixture
def analytics_cache_group(expense_test_env: tuple[TestClient, Engine, list[str]]):
    client, engine, redis_keys = expense_test_env
    member = _register_and_login(client, prefix="analytics.member", full_name="Analytics Member")
    response = client.post(
        "/api/v1/groups", headers=member["headers"], json={"name": "Monthly analytics"}
    )
    assert response.status_code == 201, response.text
    group_id = response.json()["id"]
    key = build_monthly_analytics_cache_key(uuid.UUID(group_id), 2026, 11)
    redis_keys.append(key)
    return client, engine, group_id, member, key


def _read_monthly_report(client, group_id, member, *, year=2026, month=11):
    return client.get(
        f"/api/v1/groups/{group_id}/analytics/monthly",
        headers=member["headers"],
        params={"year": year, "month": month},
    )


def _add_analytics_expense(
    client, group_id, member, category_id, amount, expense_date="2026-11-10T12:00:00Z"
) -> None:
    response = client.post(
        f"/api/v1/groups/{group_id}/expenses",
        headers=member["headers"],
        json={
            "title": "Monthly analytics test",
            "total_amount": amount,
            "paid_by_user_id": member["id"],
            "category_id": category_id,
            "expense_date": expense_date,
            "split_type": "EQUAL",
            "splits": [{"user_id": member["id"]}],
        },
    )
    assert response.status_code == 201, response.text


def test_it01_monthly_analytics_miss_returns_postgresql_totals_and_sets_ttl(analytics_cache_group):
    client, engine, group_id, member, key = analytics_cache_group
    food_id = _get_food_category_id(engine)
    with Session(engine) as db:
        transport_id = db.scalar(select(Category.id).where(Category.code == "TRANSPORT"))
    assert transport_id is not None
    _add_analytics_expense(client, group_id, member, food_id, "20.00", "2026-10-31T23:59:59Z")
    _add_analytics_expense(client, group_id, member, food_id, "1.00", "2026-11-01T00:00:00Z")
    _add_analytics_expense(
        client, group_id, member, transport_id, "2.00", "2026-11-30T23:59:59Z"
    )
    _add_analytics_expense(client, group_id, member, food_id, "40.00", "2026-12-01T00:00:00Z")
    assert redis_client.get(key) is None

    miss = _read_monthly_report(client, group_id, member)

    assert miss.status_code == 200, miss.text
    assert miss.headers["X-Cache-Status"] == "MISS"
    assert miss.json() == {
        "group_id": group_id, "year": 2026, "month": 11,
        "total_amount": "3.00", "total_expenses_count": 2,
        "categories": [
            {"category_id": food_id, "category_name": "Ăn uống", "amount": "1.00",
             "expense_count": 1, "percentage": "33.33"},
            {"category_id": transport_id, "category_name": "Di chuyển", "amount": "2.00",
             "expense_count": 1, "percentage": "66.67"},
        ],
    }
    assert redis_client.get(key) is not None
    assert 0 < redis_client.ttl(key) <= 900


def test_it02_monthly_analytics_hit_returns_same_report_without_querying_expenses(analytics_cache_group):
    client, engine, group_id, member, _ = analytics_cache_group
    _add_analytics_expense(client, group_id, member, _get_food_category_id(engine), "12.30")
    expense_queries = []

    def record_expense_queries(_conn, _cursor, statement, _params, _context, _executemany):
        sql = " ".join(statement.lower().split())
        if "from expenses" in sql:
            expense_queries.append(sql)

    event.listen(engine, "before_cursor_execute", record_expense_queries)
    try:
        miss = _read_monthly_report(client, group_id, member)
        assert miss.status_code == 200, miss.text
        assert miss.headers["X-Cache-Status"] == "MISS"
        assert len(expense_queries) == 1
        assert "sum(" in expense_queries[0] and "group by" in expense_queries[0]
        expense_queries.clear()

        hit = _read_monthly_report(client, group_id, member)

        assert hit.status_code == 200, hit.text
        assert hit.headers["X-Cache-Status"] == "HIT"
        assert hit.json() == miss.json()
        assert expense_queries == []
    finally:
        event.remove(engine, "before_cursor_execute", record_expense_queries)


def test_it03_new_expense_invalidates_a_hot_month_and_recaches_updated_totals(analytics_cache_group):
    client, engine, group_id, member, key = analytics_cache_group
    food_id = _get_food_category_id(engine)
    _add_analytics_expense(client, group_id, member, food_id, "3.00")
    miss = _read_monthly_report(client, group_id, member)
    assert miss.status_code == 200 and miss.headers["X-Cache-Status"] == "MISS"
    hit = _read_monthly_report(client, group_id, member)
    assert hit.status_code == 200 and hit.headers["X-Cache-Status"] == "HIT"
    assert hit.json()["total_amount"] == "3.00"

    _add_analytics_expense(client, group_id, member, food_id, "1.00")
    assert redis_client.get(key) is None

    updated = _read_monthly_report(client, group_id, member)
    assert updated.status_code == 200, updated.text
    assert updated.headers["X-Cache-Status"] == "MISS"
    assert updated.json()["total_amount"] == "4.00"
    assert updated.json()["total_expenses_count"] == 2
    assert updated.json()["categories"][0]["expense_count"] == 2
    recached = _read_monthly_report(client, group_id, member)
    assert recached.status_code == 200 and recached.headers["X-Cache-Status"] == "HIT"
    assert recached.json() == updated.json()


def test_it04_outsider_cannot_read_a_hot_monthly_report(analytics_cache_group):
    client, engine, group_id, member, key = analytics_cache_group
    outsider = _register_and_login(client, prefix="analytics.outsider", full_name="Outside User")
    _add_analytics_expense(client, group_id, member, _get_food_category_id(engine), "12.30")
    miss = _read_monthly_report(client, group_id, member)
    assert miss.status_code == 200 and miss.headers["X-Cache-Status"] == "MISS"
    hit = _read_monthly_report(client, group_id, member)
    assert hit.status_code == 200 and hit.headers["X-Cache-Status"] == "HIT"
    assert hit.json()["total_amount"] == "12.30"
    cached = redis_client.get(key)
    assert cached is not None

    denied = _read_monthly_report(client, group_id, outsider)

    _assert_error_envelope(denied, expected_status=403, expected_code="GROUP_ACCESS_DENIED")
    assert "X-Cache-Status" not in denied.headers
    assert redis_client.get(key) == cached


@pytest.mark.parametrize(("year", "month"), [(2026, 11), (9999, 12)])
def test_monthly_analytics_caches_an_empty_month(analytics_cache_group, expense_test_env, year, month):
    client, _, group_id, member, default_key = analytics_cache_group
    key = build_monthly_analytics_cache_key(uuid.UUID(group_id), year, month)
    if key != default_key:
        expense_test_env[2].append(key)

    empty = _read_monthly_report(client, group_id, member, year=year, month=month)

    assert empty.status_code == 200, empty.text
    assert empty.headers["X-Cache-Status"] == "MISS"
    assert empty.json() == {
        "group_id": group_id, "year": year, "month": month,
        "total_amount": "0.00", "total_expenses_count": 0, "categories": [],
    }
    cached = _read_monthly_report(client, group_id, member, year=year, month=month)
    assert cached.status_code == 200 and cached.headers["X-Cache-Status"] == "HIT"
    assert cached.json() == empty.json()
