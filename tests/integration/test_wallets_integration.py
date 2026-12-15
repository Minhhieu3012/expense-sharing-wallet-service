import os
import subprocess
import sys
from collections.abc import Generator
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from threading import Barrier
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from httpx import Response
from sqlalchemy import create_engine, delete, event, select
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.database import get_db
from app.core.jwt import create_access_token
from app.main import app
from app.models.user import User
from app.models.wallet import LedgerTransaction, Wallet

WALLETS_URL = "/api/v1/wallets"


@pytest.fixture(scope="module")
def wallet_engine() -> Generator[Engine, None, None]:
    engine = create_engine(settings.TEST_DATABASE_URL, pool_pre_ping=True)
    try:
        assert engine.dialect.name == "postgresql", "Wallet integration tests require PostgreSQL."
        subprocess.run(
            [sys.executable, "-m", "alembic", "upgrade", "head"],
            check=True,
            env={**os.environ, "ALEMBIC_DATABASE_URL": settings.TEST_DATABASE_URL},
        )
        yield engine
    finally:
        engine.dispose()


@pytest.fixture()
def wallet_client(
    wallet_engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> Generator[TestClient, None, None]:
    def override_get_db() -> Generator[Session, None, None]:
        with Session(wallet_engine, autoflush=False, expire_on_commit=False) as db:
            yield db

    monkeypatch.setitem(app.dependency_overrides, get_db, override_get_db)
    with TestClient(app, raise_server_exceptions=False) as client:
        yield client


@pytest.fixture()
def wallet_users(
    wallet_engine: Engine,
) -> Generator[tuple[Wallet, Wallet], None, None]:
    user_ids = [uuid4(), uuid4()]
    wallet_ids = [uuid4(), uuid4()]
    wallets = [
        Wallet(id=wallet_id, user_id=user_id, balance=Decimal(balance), currency="VND")
        for wallet_id, user_id, balance in zip(wallet_ids, user_ids, ("0.00", "700.00"))
    ]
    with Session(wallet_engine, expire_on_commit=False) as db:
        db.add_all(
            [
                User(
                    id=user_id,
                    email=f"{user_id}@wallet-integration.example.com",
                    full_name="Wallet Integration User",
                    password_hash="unused",
                )
                for user_id in user_ids
            ]
        )
        db.flush()
        db.add_all(wallets)
        db.commit()
    try:
        yield wallets[0], wallets[1]
    finally:
        with Session(wallet_engine) as db:
            db.execute(delete(LedgerTransaction).where(LedgerTransaction.wallet_id.in_(wallet_ids)))
            db.execute(delete(Wallet).where(Wallet.id.in_(wallet_ids)))
            db.execute(delete(User).where(User.id.in_(user_ids)))
            db.commit()


def _auth(wallet: Wallet) -> dict[str, str]:
    return {"Authorization": f"Bearer {create_access_token(wallet.user_id)}"}


def _ledger_rows(engine: Engine, wallet_id: UUID) -> list[LedgerTransaction]:
    with Session(engine) as db:
        return list(
            db.scalars(
                select(LedgerTransaction)
                .where(LedgerTransaction.wallet_id == wallet_id)
                .order_by(LedgerTransaction.created_at, LedgerTransaction.id)
            )
        )


def test_get_personal_wallet(
    wallet_client: TestClient, wallet_users: tuple[Wallet, Wallet]
) -> None:
    own_wallet, other_wallet = wallet_users
    for wallet, balance in ((own_wallet, "0.00"), (other_wallet, "700.00")):
        response = wallet_client.get(f"{WALLETS_URL}/me", headers=_auth(wallet))
        assert response.status_code == 200, response.text
        assert response.json() == {
            "wallet_id": str(wallet.id),
            "user_id": str(wallet.user_id),
            "balance": balance,
            "currency": "VND",
            "updated_at": wallet.updated_at.astimezone(timezone.utc).isoformat().replace("+00:00", "Z"),
        }


def test_top_ups_persist_a_continuous_ledger_chain(
    wallet_client: TestClient, wallet_engine: Engine, wallet_users: tuple[Wallet, Wallet]
) -> None:
    wallet, _ = wallet_users
    headers = _auth(wallet)
    ledger_ids = []
    for amount, expected_balance in (("10.25", "10.25"), ("0.05", "10.30"), ("200.00", "210.30")):
        response = wallet_client.post(
            f"{WALLETS_URL}/top-up",
            headers=headers,
            json={"amount": amount, "reference_note": f"Nạp {amount}"},
        )
        assert response.status_code == 200, response.text
        assert response.json()["wallet_id"] == str(wallet.id)
        assert response.json()["balance"] == expected_balance
        ledger_ids.append(UUID(response.json()["ledger_entry_id"]))

    assert len(set(ledger_ids)) == 3
    stored_rows = _ledger_rows(wallet_engine, wallet.id)
    assert len(stored_rows) == len(ledger_ids)
    rows_by_id = {row.id: row for row in stored_rows}
    rows = [rows_by_id[entry_id] for entry_id in ledger_ids]
    assert [(format(row.balance_before, "f"), format(row.balance_after, "f")) for row in rows] == [
        ("0.00", "10.25"), ("10.25", "10.30"), ("10.30", "210.30"),
    ]
    assert [(row.transaction_type, row.reference_note) for row in rows] == [
        ("DEPOSIT", "Nạp 10.25"), ("DEPOSIT", "Nạp 0.05"), ("DEPOSIT", "Nạp 200.00"),
    ]
    assert [row.amount for row in rows] == [Decimal("10.25"), Decimal("0.05"), Decimal("200.00")]
    response = wallet_client.get(f"{WALLETS_URL}/me", headers=headers)
    assert response.status_code == 200
    assert response.json()["balance"] == "210.30"


def test_concurrent_top_ups_wait_for_the_wallet_lock_and_preserve_the_chain(
    wallet_client: TestClient, wallet_engine: Engine, wallet_users: tuple[Wallet, Wallet]
) -> None:
    wallet, _ = wallet_users
    headers = _auth(wallet)
    lock_attempts = Barrier(3)

    def wait_for_both_lock_queries(_conn, _cursor, statement, _params, _context, _executemany) -> None:
        if "FOR UPDATE" in statement and "FROM wallets" in statement:
            lock_attempts.wait(timeout=10)

    def deposit(amount: str) -> Response:
        return wallet_client.post(f"{WALLETS_URL}/top-up", headers=headers, json={"amount": amount})

    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            with Session(wallet_engine) as blocker:
                blocker.scalar(select(Wallet.id).where(Wallet.id == wallet.id).with_for_update())
                event.listen(wallet_engine, "before_cursor_execute", wait_for_both_lock_queries)
                requests = [pool.submit(deposit, amount) for amount in ("10.25", "20.35")]
                lock_attempts.wait(timeout=10)
                assert not any(request.done() for request in requests)
                blocker.rollback()
            responses = [request.result(timeout=10) for request in requests]
    finally:
        if event.contains(wallet_engine, "before_cursor_execute", wait_for_both_lock_queries):
            event.remove(wallet_engine, "before_cursor_execute", wait_for_both_lock_queries)

    assert [response.status_code for response in responses] == [200, 200]
    rows = sorted(_ledger_rows(wallet_engine, wallet.id), key=lambda row: row.balance_before)
    assert len(rows) == 2
    first, second = rows
    assert {first.amount, second.amount} == {Decimal("10.25"), Decimal("20.35")}
    assert first.balance_before == Decimal("0.00")
    assert first.balance_after == second.balance_before
    assert second.balance_after == Decimal("30.60")
    with Session(wallet_engine) as db:
        assert db.get(Wallet, wallet.id).balance == second.balance_after


def test_top_up_accepts_the_maximum_numeric_amount(
    wallet_client: TestClient, wallet_users: tuple[Wallet, Wallet]
) -> None:
    wallet, _ = wallet_users
    amount = "9999999999999.99"
    response = wallet_client.post(
        f"{WALLETS_URL}/top-up", headers=_auth(wallet), json={"amount": amount}
    )
    assert response.status_code == 200, response.text
    assert response.json()["balance"] == amount


def test_wallet_ledger_filters_paginates_and_excludes_other_wallets(
    wallet_client: TestClient, wallet_engine: Engine, wallet_users: tuple[Wallet, Wallet]
) -> None:
    wallet, other_wallet = wallet_users
    oldest = datetime(2026, 11, 1, tzinfo=timezone.utc)
    kinds = ("DEPOSIT", "SETTLEMENT_OUT", "DEPOSIT", "SETTLEMENT_IN", "DEPOSIT")
    entry_ids = sorted(uuid4() for _ in kinds)
    rows = [
        LedgerTransaction(
            id=entry_ids[index],
            wallet_id=wallet.id,
            transaction_type=kind,
            amount=Decimal("1.25"),
            balance_before=before,
            balance_after=after,
            created_at=oldest + timedelta(minutes=min(index, 2)),
        )
        for index, (kind, (before, after)) in enumerate(
            zip(kinds, ((0, "1.25"), ("1.25", 0), (0, "1.25"), ("1.25", "2.50"), ("2.50", "3.75")))
        )
    ]
    with Session(wallet_engine, expire_on_commit=False) as db:
        db.add_all(rows)
        db.add(
            LedgerTransaction(
                wallet_id=other_wallet.id,
                transaction_type="DEPOSIT",
                amount=Decimal("1.25"),
                balance_before=Decimal("698.75"),
                balance_after=Decimal("700.00"),
                created_at=oldest + timedelta(hours=1),
            )
        )
        db.commit()

    headers = _auth(wallet)
    url = f"{WALLETS_URL}/me/ledger"
    response = wallet_client.get(url, headers=headers)
    assert response.status_code == 200, response.text
    assert response.json()["meta"] == {"page": 1, "limit": 20, "total_items": 5, "total_pages": 1}
    assert [item["id"] for item in response.json()["items"]] == [str(row.id) for row in reversed(rows)]

    for page, expected_rows in ((1, [rows[4]]), (2, [rows[2]]), (3, [rows[0]]), (4, [])):
        response = wallet_client.get(
            url, headers=headers, params={"transaction_type": "DEPOSIT", "page": page, "limit": 1}
        )
        assert response.status_code == 200, response.text
        assert response.json()["meta"] == {"page": page, "limit": 1, "total_items": 3, "total_pages": 3}
        assert [item["id"] for item in response.json()["items"]] == [str(row.id) for row in expected_rows]
        for item, row in zip(response.json()["items"], expected_rows):
            assert item["transaction_type"] == "DEPOSIT"
            assert item["amount"] == "1.25"
            assert item["balance_before"] == f"{Decimal(row.balance_before):.2f}"
            assert item["balance_after"] == f"{Decimal(row.balance_after):.2f}"

    for index in (1, 3):
        response = wallet_client.get(url, headers=headers, params={"transaction_type": kinds[index]})
        assert response.status_code == 200, response.text
        assert [item["id"] for item in response.json()["items"]] == [str(rows[index].id)]


@pytest.mark.parametrize(
    "amount", ["0.00", "-0.01", "abc", "1.001", "1.230", "10000000000000.00", 1.25]
)
def test_top_up_rejects_invalid_amount_without_writing(
    amount: object,
    wallet_client: TestClient,
    wallet_engine: Engine,
    wallet_users: tuple[Wallet, Wallet],
) -> None:
    wallet, _ = wallet_users
    response = wallet_client.post(f"{WALLETS_URL}/top-up", headers=_auth(wallet), json={"amount": amount})
    assert response.status_code == 422, response.text
    error = response.json()["error"]
    assert error["code"] == "VALIDATION_ERROR"
    assert {detail["field"] for detail in error["details"]} == {"body.amount"}
    assert _ledger_rows(wallet_engine, wallet.id) == []
    with Session(wallet_engine) as db:
        assert db.get(Wallet, wallet.id).balance == Decimal("0.00")


@pytest.mark.parametrize(
    ("method", "path", "body"),
    [("GET", "/me", None), ("POST", "/top-up", {"amount": "1.00"}), ("GET", "/me/ledger", None)],
)
def test_wallet_endpoints_require_token(method: str, path: str, body: dict[str, str] | None) -> None:
    with TestClient(app) as client:
        response = client.request(method, f"{WALLETS_URL}{path}", json=body)
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "UNAUTHORIZED"


def test_top_up_rolls_back_when_postgresql_rejects_ledger_insert(
    wallet_client: TestClient, wallet_engine: Engine, wallet_users: tuple[Wallet, Wallet]
) -> None:
    wallet, _ = wallet_users
    headers = _auth(wallet)
    baseline = wallet_client.post(f"{WALLETS_URL}/top-up", headers=headers, json={"amount": "20.00"})
    assert baseline.status_code == 200, baseline.text

    writes = []
    rejected_constraints = []

    def invalidate_ledger_amount(_mapper, _connection, entry: LedgerTransaction) -> None:
        entry.amount = Decimal("0.00")

    def record_wallet_update(_conn, _cursor, statement, _params, _context, _executemany) -> None:
        if statement.startswith("UPDATE wallets "):
            writes.append(statement)

    def record_constraint_failure(context) -> None:
        rejected_constraints.append(context.original_exception.diag.constraint_name)

    event.listen(LedgerTransaction, "before_insert", invalidate_ledger_amount)
    event.listen(wallet_engine, "after_cursor_execute", record_wallet_update)
    event.listen(wallet_engine, "handle_error", record_constraint_failure)
    try:
        failed = wallet_client.post(
            f"{WALLETS_URL}/top-up", headers=headers, json={"amount": "3.75"}
        )
    finally:
        event.remove(wallet_engine, "handle_error", record_constraint_failure)
        event.remove(wallet_engine, "after_cursor_execute", record_wallet_update)
        event.remove(LedgerTransaction, "before_insert", invalidate_ledger_amount)

    assert failed.status_code == 500, failed.text
    assert failed.json()["error"]["code"] == "INTERNAL_SERVER_ERROR"
    assert len(writes) == 1
    assert rejected_constraints == ["chk_ledger_amount_positive"]
    after_failure = wallet_client.get(f"{WALLETS_URL}/me", headers=headers)
    assert after_failure.status_code == 200
    assert after_failure.json()["balance"] == "20.00"
    assert after_failure.json()["updated_at"] == baseline.json()["updated_at"]
    entries = _ledger_rows(wallet_engine, wallet.id)
    assert [str(entry.id) for entry in entries] == [baseline.json()["ledger_entry_id"]]
