import os
import subprocess
import sys
from collections.abc import Generator
from datetime import datetime, timezone
from decimal import Decimal
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event, select
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.database import get_db
from app.core.jwt import create_access_token
from app.main import app
from app.models.category import Category
from app.models.expense import Expense, ExpenseSplit
from app.models.group import Group, GroupMember
from app.models.settlement import Settlement
from app.models.user import User
from app.services.group_balances_service import (
    get_member_unsettled_pairwise_debts,
    get_pairwise_net_debt,
)


@pytest.fixture(scope="module")
def balance_engine() -> Generator[Engine, None, None]:
    env = {**os.environ, "ALEMBIC_DATABASE_URL": settings.TEST_DATABASE_URL}
    migration = subprocess.run([sys.executable, "-m", "alembic", "upgrade", "head"], env=env)
    if migration.returncode:
        pytest.fail("Alembic could not migrate the PostgreSQL test database.", pytrace=False)
    engine = create_engine(settings.TEST_DATABASE_URL)
    try:
        yield engine
    finally:
        engine.dispose()


@pytest.fixture
def balance_context(
    balance_engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> Generator[tuple[TestClient, Session, UUID, UUID, dict[str, UUID]], None, None]:
    with balance_engine.connect() as connection, connection.begin() as transaction:
        with Session(bind=connection, join_transaction_mode="create_savepoint") as db:
            users = {name: uuid4() for name in ("Alice", "Bob", "Charlie", "Diana", "Outsider")}
            db.add_all(
                [
                    User(id=user_id, email=f"{user_id}@test.example", full_name=name, password_hash="unused")
                    for name, user_id in users.items()
                ]
            )
            db.flush()
            group_id, other_group_id = uuid4(), uuid4()
            for identifier in (group_id, other_group_id):
                db.add(Group(id=identifier, name="Balances test", created_by=users["Alice"]))
                db.flush()
                db.add_all(
                    [
                        GroupMember(
                            group_id=identifier, user_id=users[name],
                            role="ADMIN" if name == "Alice" else "MEMBER",
                        )
                        for name in ("Alice", "Bob", "Charlie", "Diana")
                    ]
                )
            db.flush()
            monkeypatch.setitem(app.dependency_overrides, get_db, lambda: db)
            with TestClient(app) as client:
                yield client, db, group_id, other_group_id, users
        transaction.rollback()


def _headers(user_id: UUID) -> dict[str, str]:
    return {"Authorization": f"Bearer {create_access_token(user_id)}"}


def test_empty_group_returns_no_debts(balance_context) -> None:
    client, _, group_id, _, users = balance_context
    response = client.get(f"/api/v1/groups/{group_id}/balances", headers=_headers(users["Alice"]))
    assert response.status_code == 200
    assert response.json() == {"group_id": str(group_id), "debts": []}


def test_member_can_be_removed_without_unsettled_balances(balance_context) -> None:
    client, db, group_id, _, users = balance_context
    assert get_member_unsettled_pairwise_debts(db, group_id, users["Bob"]) == []
    response = client.delete(
        f"/api/v1/groups/{group_id}/members/{users['Bob']}", headers=_headers(users["Alice"])
    )
    assert response.status_code == 204
    assert db.get(GroupMember, (group_id, users["Bob"])) is None


@pytest.mark.parametrize(
    ("scenario", "status_code", "error_code"),
    [
        ("outsider", 403, "GROUP_ACCESS_DENIED"),
        ("missing", 404, "GROUP_NOT_FOUND"),
    ],
)
def test_group_balances_authorizes_the_caller(balance_context, scenario, status_code, error_code) -> None:
    client, _, group_id, _, users = balance_context
    if scenario == "missing":
        group_id = uuid4()
    user_id = users["Outsider" if scenario == "outsider" else "Alice"]
    response = client.get(f"/api/v1/groups/{group_id}/balances", headers=_headers(user_id))
    assert response.status_code == status_code
    assert response.json()["error"]["code"] == error_code


def test_crossed_expenses_and_settlements_feed_balances_settle_and_member_removal(balance_context) -> None:
    client, db, group_id, other_group_id, users = balance_context
    alice, bob, charlie, diana = (users[name] for name in ("Alice", "Bob", "Charlie", "Diana"))
    category_id = db.scalar(select(Category.id).where(Category.code == "FOOD"))
    assert category_id is not None
    for target_group, payer, allocations in (
        (group_id, alice, [(bob, "10.25"), (charlie, "8.00")]),
        (group_id, alice, [(bob, "2.00")]),
        (group_id, bob, [(alice, "3.00"), (diana, "7.00")]),
        (group_id, charlie, [(alice, "2.00"), (diana, "4.00")]),
        (group_id, diana, [(bob, "5.00")]),
        (other_group_id, alice, [(bob, "50.00")]),
    ):
        splits = [(user_id, Decimal(amount)) for user_id, amount in allocations]
        splits.append((payer, Decimal("1.00")))
        db.add(
            Expense(
                group_id=target_group,
                paid_by_user_id=payer,
                created_by_user_id=payer,
                category_id=category_id,
                title="Balances test",
                total_amount=sum((amount for _, amount in splits), Decimal("0.00")),
                split_type="EXACT",
                expense_date=datetime.now(timezone.utc),
                splits=[ExpenseSplit(user_id=user_id, amount=amount) for user_id, amount in splits],
            )
        )
    db.add_all(
        [
            Settlement(group_id=target_group, payer_user_id=payer, payee_user_id=alice, amount=Decimal(amount))
            for target_group, payer, amount in (
                (group_id, bob, "1.20"), (group_id, bob, "0.05"),
                (group_id, charlie, "6.00"), (other_group_id, bob, "4.00"),
            )
        ]
    )
    db.flush()

    queries = []

    @event.listens_for(db, "do_orm_execute")
    def capture_query(state) -> None:
        queries.append(state.statement)

    response = client.get(f"/api/v1/groups/{group_id}/balances", headers=_headers(alice))
    assert response.status_code == 200
    assert response.json()["group_id"] == str(group_id)
    debts = response.json()["debts"]
    expected = {(bob, alice): "8.00", (diana, bob): "2.00", (diana, charlie): "4.00"}
    returned_pairs = [(UUID(item["from_user"]["id"]), UUID(item["to_user"]["id"])) for item in debts]
    assert returned_pairs == sorted(expected)
    names = {user_id: name for name, user_id in users.items()}
    for item, (payer_id, payee_id) in zip(debts, returned_pairs):
        assert item["amount"] == expected[payer_id, payee_id]
        assert item["from_user"]["full_name"] == names[payer_id]
        assert item["to_user"]["full_name"] == names[payee_id]
    assert len(queries) == 3  # Người dùng từ JWT, quyền thành viên, và truy vấn dữ liệu công nợ.

    assert get_pairwise_net_debt(db, group_id, bob, alice) == Decimal("8.00")
    assert get_pairwise_net_debt(db, group_id, alice, bob) == Decimal("0.00")
    assert get_pairwise_net_debt(db, group_id, charlie, alice) == Decimal("0.00")
    assert get_pairwise_net_debt(db, group_id, alice, alice) == Decimal("0.00")
    assert dict(get_member_unsettled_pairwise_debts(db, group_id, bob)) == {
        alice: Decimal("-8.00"), diana: Decimal("2.00"),
    }

    for member_id in (diana, charlie):
        blocked = client.delete(
            f"/api/v1/groups/{group_id}/members/{member_id}", headers=_headers(alice)
        )
        assert blocked.status_code == 400
        assert blocked.json()["error"]["code"] == "MEMBER_HAS_UNSETTLED_DEBT"
    assert get_member_unsettled_pairwise_debts(db, group_id, users["Outsider"]) == []
