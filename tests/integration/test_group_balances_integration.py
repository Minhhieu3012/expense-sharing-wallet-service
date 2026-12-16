import os
import subprocess
import sys
from collections.abc import Generator
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from decimal import Decimal
from threading import Barrier
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, delete, event, select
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
from app.models.wallet import LedgerTransaction, Wallet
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


@pytest.fixture
def settlement_context(balance_engine, monkeypatch):
    alice, bob = uuid4(), uuid4()
    group_ids = (uuid4(), uuid4())
    wallet_ids = (uuid4(), uuid4())
    with Session(balance_engine) as db:
        db.add_all(
            User(id=user_id, email=f"{user_id}@settle.example", full_name=name, password_hash="unused")
            for user_id, name in ((alice, "Alice"), (bob, "Bob"))
        )
        db.flush()
        db.add_all(
            Wallet(id=wallet_id, user_id=user_id, balance=Decimal("200.00"))
            for wallet_id, user_id in zip(wallet_ids, (alice, bob))
        )
        db.add_all(Group(id=group_id, name="Settlement test", created_by=alice) for group_id in group_ids)
        db.flush()
        category_id = db.scalar(select(Category.id).where(Category.code == "FOOD"))
        for group_id, debtor, creditor in ((group_ids[0], alice, bob), (group_ids[1], bob, alice)):
            db.add_all(
                GroupMember(group_id=group_id, user_id=user_id, role="ADMIN")
                for user_id in (alice, bob)
            )
            db.add(
                Expense(
                    group_id=group_id, paid_by_user_id=creditor, created_by_user_id=creditor,
                    category_id=category_id, title="Settlement test", total_amount=Decimal("100.00"),
                    split_type="EXACT", expense_date=datetime.now(timezone.utc),
                    splits=[ExpenseSplit(user_id=debtor, amount=Decimal("100.00"))],
                )
            )
        db.commit()

    def override_get_db():
        with Session(balance_engine, autoflush=False, expire_on_commit=False) as db:
            yield db

    monkeypatch.setitem(app.dependency_overrides, get_db, override_get_db)
    try:
        with TestClient(app, raise_server_exceptions=False) as client:
            yield client, group_ids, (alice, bob), wallet_ids
    finally:
        with Session(balance_engine) as db:
            db.execute(delete(LedgerTransaction).where(LedgerTransaction.wallet_id.in_(wallet_ids)))
            db.execute(delete(Wallet).where(Wallet.id.in_(wallet_ids)))
            db.execute(delete(Settlement).where(Settlement.group_id.in_(group_ids)))
            db.execute(delete(Expense).where(Expense.group_id.in_(group_ids)))
            db.execute(delete(Group).where(Group.id.in_(group_ids)))
            db.execute(delete(User).where(User.id.in_((alice, bob))))
            db.commit()


def _settle(client, group_id, payer_id, payee_id, amount):
    return client.post(
        f"/api/v1/groups/{group_id}/settle",
        headers=_headers(payer_id),
        json={"payee_id": str(payee_id), "amount": amount, "note": "Payment"},
    )


@pytest.mark.parametrize(("target_index", "expected_remaining"), [(0, "-0.01"), (1, "0.01")])
def test_it04_delete_member_after_top_up_and_full_settlement(
    settlement_context, balance_engine, target_index, expected_remaining
):
    client, (other_group_id, group_id), (alice, bob), (_, bob_wallet) = settlement_context
    parties = (bob, alice)
    target, actor = parties[target_index], parties[1 - target_index]
    delete_url = f"/api/v1/groups/{group_id}/members/{target}"
    with Session(balance_engine) as db:
        db.get(Wallet, bob_wallet).balance = Decimal("0.00")
        db.commit()

    blocked = client.delete(delete_url, headers=_headers(actor))
    assert blocked.status_code == 400, blocked.text
    assert blocked.json()["error"]["code"] == "MEMBER_HAS_UNSETTLED_DEBT"

    deposit = client.post(
        "/api/v1/wallets/top-up", headers=_headers(bob), json={"amount": "100.00"}
    )
    assert deposit.status_code == 200, deposit.text
    assert deposit.json()["balance"] == "100.00"

    partial_payment = _settle(client, group_id, bob, alice, "99.99")
    assert partial_payment.status_code == 200, partial_payment.text
    blocked = client.delete(delete_url, headers=_headers(actor))
    assert blocked.status_code == 400, blocked.text
    error = blocked.json()["error"]
    assert set(error) == {"code", "message", "details"}
    assert error["code"] == "MEMBER_HAS_UNSETTLED_DEBT"
    assert error["message"]
    assert error["details"] == {
        "group_id": str(group_id),
        "user_id": str(target),
        "unsettled_balances": [
            {"counterparty_user_id": str(actor), "net_amount": expected_remaining},
        ],
    }
    with Session(balance_engine) as db:
        assert db.get(GroupMember, (group_id, target)) is not None

    final_payment = _settle(client, group_id, bob, alice, "0.01")
    assert final_payment.status_code == 200, final_payment.text
    removed = client.delete(delete_url, headers=_headers(actor))
    assert removed.status_code == 204, removed.text
    assert removed.content == b""
    with Session(balance_engine) as db:
        assert db.get(GroupMember, (group_id, target)) is None
        assert db.get(GroupMember, (other_group_id, target)) is not None
        assert get_pairwise_net_debt(db, other_group_id, alice, bob) == Decimal("100.00")


def _assert_no_settlement_writes(engine, group_id, wallet_ids, balances):
    with Session(engine) as db:
        assert [db.get(Wallet, wallet_id).balance for wallet_id in wallet_ids] == balances
        assert db.scalars(select(Settlement).where(Settlement.group_id == group_id)).all() == []
        ledger = select(LedgerTransaction).where(LedgerTransaction.wallet_id.in_(wallet_ids))
        assert db.scalars(ledger).all() == []


@pytest.mark.parametrize(
    ("amount", "payer_after", "payee_after", "remaining"),
    [
        pytest.param("30.25", "169.75", "230.25", "69.75", id="partial"),
        pytest.param("100.00", "100.00", "300.00", None, id="full"),
    ],
)
def test_it01_settlement_writes_wallets_ledger_and_updates_balances_api(
    settlement_context, balance_engine, amount, payer_after, payee_after, remaining
):
    client, (group_id, _), (alice, bob), (alice_wallet, bob_wallet) = settlement_context
    response = _settle(client, group_id, alice, bob, amount)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["payer_user_id"] == str(alice)
    assert body["payee_user_id"] == str(bob)
    assert body["amount"] == amount
    assert body["sender_new_balance"] == payer_after

    with Session(balance_engine) as db:
        settlements = db.scalars(select(Settlement).where(Settlement.group_id == group_id)).all()
        assert len(settlements) == 1
        settlement = settlements[0]
        assert str(settlement.id) == body["settlement_id"]
        assert (settlement.group_id, settlement.amount, settlement.note) == (
            group_id, Decimal(amount), "Payment",
        )
        assert settlement.settled_at == datetime.fromisoformat(body["settled_at"])
        assert db.get(Wallet, alice_wallet).balance == Decimal(payer_after)
        assert db.get(Wallet, bob_wallet).balance == Decimal(payee_after)
        entries = db.scalars(
            select(LedgerTransaction).where(LedgerTransaction.wallet_id.in_((alice_wallet, bob_wallet)))
        ).all()
        assert len(entries) == 2
        assert all(entry.reference_id == settlement.id for entry in entries)
        assert {
            row.transaction_type: (row.wallet_id, row.amount, row.balance_before, row.balance_after)
            for row in entries
        } == {
            "SETTLEMENT_OUT": (alice_wallet, Decimal(amount), Decimal("200.00"), Decimal(payer_after)),
            "SETTLEMENT_IN": (bob_wallet, Decimal(amount), Decimal("200.00"), Decimal(payee_after)),
        }

    balances = client.get(f"/api/v1/groups/{group_id}/balances", headers=_headers(alice))
    assert balances.status_code == 200, balances.text
    expected_debts = []
    if remaining is not None:
        expected_debts.append(
            {
                "from_user": {"id": str(alice), "full_name": "Alice"},
                "to_user": {"id": str(bob), "full_name": "Bob"},
                "amount": remaining,
            }
        )
    assert balances.json() == {"group_id": str(group_id), "debts": expected_debts}


@pytest.mark.parametrize(
    ("payer_balance", "payee_balance", "error_code"),
    [
        ("9.99", "200.00", "INSUFFICIENT_BALANCE"),
        ("200.00", "9999999999999.99", "WALLET_BALANCE_LIMIT_EXCEEDED"),
    ],
)
def test_it02_settlement_rejects_invalid_wallet_balances(
    settlement_context, balance_engine, payer_balance, payee_balance, error_code
):
    client, (group_id, _), (alice, bob), wallet_ids = settlement_context
    balances = [Decimal(payer_balance), Decimal(payee_balance)]
    with Session(balance_engine) as db:
        for wallet_id, balance in zip(wallet_ids, balances):
            db.get(Wallet, wallet_id).balance = balance
        db.commit()
    response = _settle(client, group_id, alice, bob, "10.00")
    assert response.status_code == 400, response.text
    body = response.json()
    assert set(body) == {"error"}
    assert set(body["error"]) == {"code", "message", "details"}
    assert body["error"]["code"] == error_code
    assert body["error"]["message"]
    _assert_no_settlement_writes(balance_engine, group_id, wallet_ids, balances)


def test_it03_settlement_rolls_back_every_write_when_ledger_insert_fails(
    settlement_context, balance_engine
):
    client, (group_id, _), (alice, bob), wallet_ids = settlement_context
    writes_before_fault = []

    def invalidate_incoming_amount(_mapper, connection, entry):
        if entry.transaction_type == "SETTLEMENT_IN":
            settlement_amount = connection.scalar(
                select(Settlement.amount).where(Settlement.id == entry.reference_id)
            )
            balances = dict(connection.execute(
                select(Wallet.id, Wallet.balance).where(Wallet.id.in_(wallet_ids))
            ).all())
            writes_before_fault.append((settlement_amount, balances))
            entry.amount = Decimal("0.00")

    event.listen(LedgerTransaction, "before_insert", invalidate_incoming_amount)
    try:
        response = _settle(client, group_id, alice, bob, "10.00")
    finally:
        event.remove(LedgerTransaction, "before_insert", invalidate_incoming_amount)
    assert response.status_code == 500
    assert response.json()["error"]["code"] == "INTERNAL_SERVER_ERROR"
    assert writes_before_fault == [
        (Decimal("10.00"), {wallet_ids[0]: Decimal("190.00"), wallet_ids[1]: Decimal("210.00")}),
    ]
    _assert_no_settlement_writes(balance_engine, group_id, wallet_ids, [Decimal("200.00")] * 2)


@pytest.mark.parametrize("opposite_directions", [True, False])
def test_concurrent_settlements_use_ordered_locks_and_recheck_debt(
    settlement_context, balance_engine, opposite_directions
):
    client, (first_group, second_group), (alice, bob), wallet_ids = settlement_context
    barrier = Barrier(2, timeout=10)
    lock_queries = []

    def synchronize_wallet_locks(_conn, _cursor, statement, _params, _context, _executemany):
        if "FROM wallets" in statement and "FOR UPDATE" in statement:
            lock_queries.append(statement)
            barrier.wait()

    event.listen(balance_engine, "before_cursor_execute", synchronize_wallet_locks)
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(_settle, client, first_group, alice, bob, "70.00")
            if opposite_directions:
                second = pool.submit(_settle, client, second_group, bob, alice, "30.00")
            else:
                second = pool.submit(_settle, client, first_group, alice, bob, "70.00")
            responses = [first.result(timeout=15), second.result(timeout=15)]
    finally:
        event.remove(balance_engine, "before_cursor_execute", synchronize_wallet_locks)

    assert len(lock_queries) == 2
    assert all("ORDER BY wallets.user_id ASC FOR UPDATE" in statement for statement in lock_queries)
    if opposite_directions:
        assert [res.status_code for res in responses] == [200, 200]
        expected = (Decimal("160.00"), Decimal("240.00"))
        expected_count = 2
    else:
        assert sorted(res.status_code for res in responses) == [200, 400]
        rejected = next(res for res in responses if res.status_code == 400)
        assert rejected.json()["error"]["code"] == "OVER_SETTLEMENT_AMOUNT"
        assert rejected.json()["error"]["details"]["outstanding_amount"] == "30.00"
        expected = (Decimal("130.00"), Decimal("270.00"))
        expected_count = 1
    with Session(balance_engine) as db:
        assert tuple(db.get(Wallet, wallet_id).balance for wallet_id in wallet_ids) == expected
        settlements = db.scalars(select(Settlement).where(Settlement.group_id.in_((first_group, second_group))))
        assert len(settlements.all()) == expected_count
