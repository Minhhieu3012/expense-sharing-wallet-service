import logging
import os
import subprocess
import sys
import uuid
from collections.abc import Generator
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, delete, event, select
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import settings
from app.core.database import get_db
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

TEST_EMAIL_DOMAIN = "@expense-list-test.example.com"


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


@contextmanager
def count_sql_queries(engine: Engine) -> Generator[list[str], None, None]:
    """Gắn SQLAlchemy event listener (before_cursor_execute) để đếm chính xác mọi câu lệnh SQL phát sinh."""
    executed_statements: list[str] = []

    def _before_cursor_execute(
        _conn: Any,
        _cursor: Any,
        statement: str,
        _parameters: Any,
        _context: Any,
        _executemany: bool,
    ) -> None:
        executed_statements.append(statement)

    event.listen(engine, "before_cursor_execute", _before_cursor_execute)
    try:
        yield executed_statements
    finally:
        event.remove(engine, "before_cursor_execute", _before_cursor_execute)


@pytest.fixture(scope="module")
def migrated_list_test_engine() -> Generator[Engine, None, None]:
    """Đảm bảo expense_test_db đã chạy đủ migrations và hỗ trợ bật SQL_ECHO=True qua env."""
    env = os.environ.copy()
    env["ALEMBIC_DATABASE_URL"] = settings.TEST_DATABASE_URL

    subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        check=True,
        env=env,
    )

    sql_echo = os.getenv("SQL_ECHO", str(settings.SQL_ECHO)).strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }
    engine = create_engine(
        settings.TEST_DATABASE_URL,
        echo=sql_echo,
        pool_pre_ping=True,
    )
    yield engine
    engine.dispose()


@pytest.fixture()
def expense_list_test_env(
    migrated_list_test_engine: Engine,
) -> Generator[tuple[TestClient, Engine], None, None]:
    """Ghi đè get_db sang expense_test_db và dọn sạch dữ liệu sau mỗi test."""
    _cleanup_test_data(migrated_list_test_engine)

    test_session_local = sessionmaker(
        bind=migrated_list_test_engine,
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
            yield client, migrated_list_test_engine
        finally:
            app.dependency_overrides.clear()
            _cleanup_test_data(migrated_list_test_engine)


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
    return {
        "id": user_id,
        "email": email,
        "full_name": full_name,
        "headers": {"Authorization": f"Bearer {login_res.json()['access_token']}"},
    }


def _seed_group_with_expenses(
    client: TestClient,
    engine: Engine,
    *,
    prefix: str,
    expense_count: int = 25,
) -> tuple[str, dict[str, Any], dict[str, Any], dict[str, Any], list[int]]:
    alice = _register_and_login(client, prefix=f"{prefix}.alice", full_name="Nguyễn Văn A")
    bob = _register_and_login(client, prefix=f"{prefix}.bob", full_name="Trần Thị B")
    charlie = _register_and_login(client, prefix=f"{prefix}.charlie", full_name="Lê Văn C")

    grp_res = client.post(
        "/api/v1/groups",
        json={"name": f"Nhóm kiểm chứng N+1 {prefix}", "currency": "VND"},
        headers=alice["headers"],
    )
    assert grp_res.status_code == 201
    group_id = grp_res.json()["id"]

    for member in (bob, charlie):
        add_res = client.post(
            f"/api/v1/groups/{group_id}/members",
            json={"email": member["email"]},
            headers=alice["headers"],
        )
        assert add_res.status_code == 201

    members = [alice, bob, charlie]
    base_time = datetime(2026, 11, 1, 10, 0, 0, tzinfo=timezone.utc)

    with Session(engine) as session:
        category_ids = list(
            session.scalars(select(Category.id).order_by(Category.id.asc())).all()
        )
        assert len(category_ids) >= 3

        expenses_to_insert: list[Expense] = []
        splits_to_insert: list[ExpenseSplit] = []

        for idx in range(expense_count):
            payer = members[idx % len(members)]
            cat_id = category_ids[idx % len(category_ids)]
            exp_id = uuid.uuid4()
            expenses_to_insert.append(
                Expense(
                    id=exp_id,
                    group_id=uuid.UUID(group_id),
                    paid_by_user_id=uuid.UUID(payer["id"]),
                    created_by_user_id=uuid.UUID(alice["id"]),
                    category_id=cat_id,
                    title=f"Khoản chi #{idx + 1:02d}",
                    total_amount=Decimal("300000.00"),
                    split_type="EQUAL",
                    expense_date=base_time + timedelta(hours=idx),
                )
            )
            for member in members:
                splits_to_insert.append(
                    ExpenseSplit(
                        id=uuid.uuid4(),
                        expense_id=exp_id,
                        user_id=uuid.UUID(member["id"]),
                        amount=Decimal("100000.00"),
                        percentage=None,
                    )
                )

        session.add_all(expenses_to_insert)
        session.flush()
        session.add_all(splits_to_insert)
        session.commit()

    return group_id, alice, bob, charlie, category_ids


def test_get_expenses_eliminates_n_plus_1_with_constant_sql_query_count(
    expense_list_test_env: tuple[TestClient, Engine],
) -> None:
    """Chứng minh tổng số câu SQL phát sinh là hằng số cố định (5 câu: auth + member + count + expenses+N:1 + splits+user)
    bất kể limit=1, 5, 20 hay 25 (không phát sinh N+1 query theo số bản ghi).
    """
    client, engine = expense_list_test_env
    group_id, alice, _bob, _charlie, _cat_ids = _seed_group_with_expenses(
        client,
        engine,
        prefix="nplus1",
        expense_count=25,
    )

    query_counts_by_limit: dict[int, int] = {}
    statements_for_limit_20: list[str] = []

    for limit in (1, 5, 20, 25):
        with count_sql_queries(engine) as executed_queries:
            res = client.get(
                f"/api/v1/groups/{group_id}/expenses",
                params={"page": 1, "limit": limit},
                headers=alice["headers"],
            )

        assert res.status_code == 200
        body = res.json()
        assert len(body["items"]) == limit
        assert body["meta"]["page"] == 1
        assert body["meta"]["limit"] == limit
        assert body["meta"]["total_items"] == 25

        # Xác nhận sắp xếp giảm dần theo expense_date và đủ dữ liệu lồng nhau
        dates = [item["expense_date"] for item in body["items"]]
        assert dates == sorted(dates, reverse=True)
        for item in body["items"]:
            assert item["paid_by"]["full_name"] in {"Nguyễn Văn A", "Trần Thị B", "Lê Văn C"}
            assert bool(item["category"]["name"])
            assert len(item["splits"]) == 3
            assert {s["full_name"] for s in item["splits"]} == {
                "Nguyễn Văn A",
                "Trần Thị B",
                "Lê Văn C",
            }
            assert all(s["amount"] == "100000.00" for s in item["splits"])

        query_counts_by_limit[limit] = len(executed_queries)
        if limit == 20:
            statements_for_limit_20 = list(executed_queries)

    # Khẳng định tổng số câu SQL là hằng số cố định = 5, hoàn toàn không tăng theo limit (1 -> 5 -> 20 -> 25)
    assert query_counts_by_limit == {1: 5, 5: 5, 20: 5, 25: 5}

    # Đối chiếu cấu trúc chính xác của 5 câu lệnh SQL khi gọi limit=20
    assert "FROM users" in statements_for_limit_20[0]
    assert "FROM group_members" in statements_for_limit_20[1]
    assert "count(expenses.id)" in statements_for_limit_20[2]
    assert "FROM expenses" in statements_for_limit_20[3]
    assert "LEFT OUTER JOIN users" in statements_for_limit_20[3]
    assert "LEFT OUTER JOIN categories" in statements_for_limit_20[3]
    assert "ORDER BY expenses.expense_date DESC" in statements_for_limit_20[3]
    assert "FROM expense_splits" in statements_for_limit_20[4]
    assert "LEFT OUTER JOIN users" in statements_for_limit_20[4]
    assert "IN (" in statements_for_limit_20[4]


def test_get_expenses_with_sql_echo_enabled_logs_exact_five_constant_queries(
    migrated_list_test_engine: Engine,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Bật trực tiếp echo=True (SQL_ECHO=True) trên Engine thật và kiểm chứng log SQL phát sinh khi gọi limit=20."""
    _cleanup_test_data(migrated_list_test_engine)
    echo_engine = create_engine(
        settings.TEST_DATABASE_URL,
        echo=True,
        pool_pre_ping=True,
    )
    echo_session_local = sessionmaker(
        bind=echo_engine,
        autocommit=False,
        autoflush=False,
        expire_on_commit=False,
    )

    def override_get_db() -> Generator[Session, None, None]:
        db = echo_session_local()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = override_get_db
    try:
        with TestClient(app) as client:
            group_id, alice, _bob, _charlie, _cat_ids = _seed_group_with_expenses(
                client,
                migrated_list_test_engine,
                prefix="sqlecho",
                expense_count=20,
            )

            caplog.clear()
            with (
                caplog.at_level(logging.INFO, logger="sqlalchemy.engine.Engine"),
                count_sql_queries(echo_engine) as executed_queries,
            ):
                res = client.get(
                    f"/api/v1/groups/{group_id}/expenses",
                    params={"page": 1, "limit": 20},
                    headers=alice["headers"],
                )

            assert res.status_code == 200
            assert len(res.json()["items"]) == 20
            assert len(executed_queries) == 5

            select_logs = [
                record.getMessage()
                for record in caplog.records
                if record.name == "sqlalchemy.engine.Engine"
                and record.getMessage().lstrip().startswith("SELECT ")
            ]
            assert len(select_logs) == 5
    finally:
        app.dependency_overrides.clear()
        echo_engine.dispose()
        _cleanup_test_data(migrated_list_test_engine)
