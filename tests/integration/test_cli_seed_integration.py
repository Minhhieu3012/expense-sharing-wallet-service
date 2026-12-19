import os
import subprocess
import sys
from collections import Counter
from datetime import timezone
from decimal import Decimal
from random import Random
from uuid import uuid4, uuid5

from sqlalchemy import create_engine, select

from app.core.config import settings
from app.models import Category, Expense, ExpenseSplit, GroupMember, LedgerTransaction, Settlement, Wallet
from cli import seed


def test_seeder_builds_a_consistent_benchmark_dataset_on_postgresql(monkeypatch):
    namespace = uuid4()
    monkeypatch.setattr(seed, "DATASET_NAMESPACE", namespace)
    monkeypatch.setattr(seed, "Random", lambda: Random(7))
    group_ids = [uuid5(namespace, f"group:{i}") for i in range(1, seed.GROUP_COUNT + 1)]
    subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        env={**os.environ, "ALEMBIC_DATABASE_URL": settings.TEST_DATABASE_URL},
        check=True,
    )
    engine = create_engine(settings.TEST_DATABASE_URL)
    try:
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
    finally:
        engine.dispose()
