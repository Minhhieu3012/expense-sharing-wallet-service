import os
import subprocess
import sys
from collections import Counter
from datetime import timezone
from decimal import Decimal
from random import Random
from uuid import uuid4, uuid5

import pytest
from psycopg2.errors import ForeignKeyViolation
from sqlalchemy import create_engine, delete, func, select, text
from sqlalchemy.schema import CreateSchema

from app.core import database
from app.core.config import settings
from app.models import (
    Base, Category, Expense, ExpenseSplit, Group, GroupMember, LedgerTransaction, Settlement, User, Wallet,
)
from cli import seed


@pytest.fixture(scope="module")
def seeder_test_engine():
    subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        env={**os.environ, "ALEMBIC_DATABASE_URL": settings.TEST_DATABASE_URL},
        check=True,
    )
    engine = create_engine(settings.TEST_DATABASE_URL)
    try:
        yield engine
    finally:
        engine.dispose()


def test_bulk_validation_restores_foreign_keys_and_rejects_nonempty_tables(seeder_test_engine):
    # A private schema inside a rolled-back transaction keeps existing test data untouched.
    with seeder_test_engine.connect() as db:
        schema = f"seed_{uuid4().hex}"
        db.execute(CreateSchema(schema))
        db.exec_driver_sql(f'SET LOCAL search_path TO "{schema}"')
        Base.metadata.create_all(db, checkfirst=False)
        db.execute(Category.__table__.insert().values(code="FOOD", name="Food"))
        constraints = text("""
            SELECT conname, pg_get_constraintdef(oid), convalidated
            FROM pg_constraint WHERE contype = 'f'
            AND conrelid IN ('expenses'::regclass, 'expense_splits'::regclass)
            ORDER BY conname
        """)
        initial = db.execute(constraints).all()
        assert len(initial) == 6

        with pytest.raises(ForeignKeyViolation, match="fk_expense_splits_expense"):
            with db.begin_nested(), seed._bulk_foreign_keys(db):
                seed.seed_expenses(db, 13, 5, seed_base=True)
                split_id = db.scalar(select(ExpenseSplit.id).limit(1))
                db.execute(ExpenseSplit.__table__.update().where(
                    ExpenseSplit.id == split_id,
                ).values(expense_id=uuid4()))

        assert db.execute(constraints).all() == initial
        assert db.scalar(select(func.count()).select_from(Expense)) == 0
        assert db.scalar(select(func.count()).select_from(ExpenseSplit)) == 0
        with seed._bulk_foreign_keys(db):
            seed.seed_expenses(db, 13, 5, seed_base=True)
        assert db.execute(constraints).all() == initial
        with pytest.raises(ValueError, match="requires empty"):
            with seed._bulk_foreign_keys(db):
                pytest.fail("Bulk mode accepted an existing dataset")
        assert db.scalar(select(func.count()).select_from(Expense)) == 13
        assert db.scalar(select(func.count()).select_from(ExpenseSplit)) == 26


def test_seeder_builds_a_consistent_benchmark_dataset_on_postgresql(monkeypatch, seeder_test_engine):
    namespace = uuid4()
    monkeypatch.setattr(seed, "DATASET_NAMESPACE", namespace)
    monkeypatch.setattr(seed, "Random", lambda: Random(7))
    group_ids = [uuid5(namespace, f"group:{i}") for i in range(1, seed.GROUP_COUNT + 1)]
    engine = seeder_test_engine
    with engine.connect() as connection, connection.begin() as transaction:
        payment_count, entry_count = seed.seed_expenses(connection, 25, 7, seed_base=True)
        assert payment_count > 0
        second_payments, second_entries = seed.seed_expenses(connection, 12, 5, seed_base=False)

        expenses = connection.execute(select(Expense).where(Expense.group_id.in_(group_ids))).all()
        splits = connection.execute(
            select(ExpenseSplit).where(ExpenseSplit.expense_id.in_([row.id for row in expenses]))
        ).all()
        assert len(expenses) == 37
        assert len(splits) == 74
        months = Counter(
            row.expense_date.astimezone(timezone.utc).strftime("%Y-%m") for row in expenses
        )
        assert len(months) == 12
        assert sorted(months.values()) == [3] * 11 + [4]

        members = set(connection.execute(
            select(GroupMember.group_id, GroupMember.user_id).where(GroupMember.group_id.in_(group_ids))
        ))
        categories = set(connection.scalars(select(Category.id)))
        expenses_by_id = {row.id: row for row in expenses}
        for row in expenses:
            assert row.category_id in categories
            assert (row.group_id, row.paid_by_user_id) in members
            assert row.total_amount > 0 and row.total_amount.as_tuple().exponent == -2
        split_totals = Counter()
        for split in splits:
            assert (expenses_by_id[split.expense_id].group_id, split.user_id) in members
            assert split.amount.as_tuple().exponent == -2
            split_totals[split.expense_id] += split.amount
        assert split_totals == {row.id: row.total_amount for row in expenses}

        payments = connection.execute(
            select(Settlement).where(Settlement.group_id.in_(group_ids))
        ).all()
        user_ids = {user_id for _, user_id in members}
        wallets = {
            row.user_id: row
            for row in connection.execute(select(Wallet).where(Wallet.user_id.in_(user_ids)))
        }
        ledger = connection.execute(
            select(LedgerTransaction)
            .where(LedgerTransaction.wallet_id.in_([wallet.id for wallet in wallets.values()]))
            .order_by(LedgerTransaction.created_at)
        ).all()
        assert len(payments) == payment_count + second_payments
        assert len(ledger) == entry_count + second_entries
        assert len(wallets) == 100
        for payment in payments:
            assert payment.payer_user_id != payment.payee_user_id
            assert (payment.group_id, payment.payer_user_id) in members
            assert (payment.group_id, payment.payee_user_id) in members
            assert payment.amount > 0 and payment.amount.as_tuple().exponent == -2
            entries = [row for row in ledger if row.reference_id == payment.id]
            assert len(entries) == 2
            assert {(row.wallet_id, row.transaction_type, row.amount) for row in entries} == {
                (wallets[payment.payer_user_id].id, "SETTLEMENT_OUT", payment.amount),
                (wallets[payment.payee_user_id].id, "SETTLEMENT_IN", payment.amount),
            }

        balances = {wallet.id: Decimal("0.00") for wallet in wallets.values()}
        for entry in ledger:
            delta = -entry.amount if entry.transaction_type == "SETTLEMENT_OUT" else entry.amount
            assert entry.balance_before == balances[entry.wallet_id]
            assert entry.balance_after == entry.balance_before + delta >= 0
            balances[entry.wallet_id] = entry.balance_after
        assert balances == {wallet.id: wallet.balance for wallet in wallets.values()}
        transaction.rollback()


def test_cli_commits_a_small_dataset_to_expense_test_db(
    monkeypatch, capsys, seeder_test_engine
):
    namespace = uuid4()
    group_id = uuid5(namespace, "group:1")
    user_ids = [uuid5(namespace, f"user:1:{index}") for index in (1, 2)]
    monkeypatch.setattr(seed, "DATASET_NAMESPACE", namespace)
    monkeypatch.setattr(seed, "GROUP_COUNT", 1)
    monkeypatch.setattr(seed, "MEMBERS_PER_GROUP", 2)
    monkeypatch.setattr(seed, "MIN_EXPENSES", 1)
    monkeypatch.setattr(database, "engine", seeder_test_engine)
    try:
        assert seed.main(["--count", "13", "--batch-size", "5", "--seed-base"]) == 0
        output = capsys.readouterr().out
        assert all(f"COPY progress: {count}/13" in output for count in (5, 10, 13))
        assert "Inserted 13 expenses and 26 splits" in output
        assert "ANALYZE complete." in output

        # Đọc qua connection khác để kiểm tra dữ liệu CLI đã commit.
        with seeder_test_engine.connect() as connection:
            members = set(connection.scalars(
                select(GroupMember.user_id).where(GroupMember.group_id == group_id)
            ))
            categories = set(connection.scalars(select(Category.id)))
            expenses = connection.execute(select(Expense).where(Expense.group_id == group_id)).all()
            assert len(expenses) == 13
            assert members == set(user_ids)
            rows = connection.execute(
                select(ExpenseSplit.expense_id, func.count(), func.sum(ExpenseSplit.amount))
                .join(Expense, Expense.id == ExpenseSplit.expense_id)
                .where(Expense.group_id == group_id)
                .group_by(ExpenseSplit.expense_id)
            )
            assert {expense_id: (count, total) for expense_id, count, total in rows} == {
                expense.id: (2, expense.total_amount) for expense in expenses
            }
            assert all(expense.category_id in categories for expense in expenses)
            assert all(expense.paid_by_user_id in members for expense in expenses)
            participants = set(connection.scalars(
                select(ExpenseSplit.user_id)
                .join(Expense, Expense.id == ExpenseSplit.expense_id)
                .where(Expense.group_id == group_id)
            ))
            assert participants == members
    finally:
        with seeder_test_engine.begin() as connection:
            wallet_ids = select(Wallet.id).where(Wallet.user_id.in_(user_ids))
            connection.execute(delete(LedgerTransaction).where(LedgerTransaction.wallet_id.in_(wallet_ids)))
            connection.execute(delete(Settlement).where(Settlement.group_id == group_id))
            connection.execute(delete(Expense).where(Expense.group_id == group_id))
            connection.execute(delete(Group).where(Group.id == group_id))
            connection.execute(delete(Wallet).where(Wallet.user_id.in_(user_ids)))
            connection.execute(delete(User).where(User.id.in_(user_ids)))
