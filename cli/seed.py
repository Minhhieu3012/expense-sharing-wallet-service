"""Nạp dữ liệu chi tiêu giả lập cho benchmark PostgreSQL."""

from __future__ import annotations

import argparse
from collections import defaultdict
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, nullcontext
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from io import StringIO
from random import Random
from time import perf_counter
from uuid import NAMESPACE_URL, UUID, uuid4, uuid5

from psycopg2 import Error as PsycopgError, sql
from sqlalchemy import func, select, text, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.engine import Connection
from sqlalchemy.exc import SQLAlchemyError

from app.models import (
    Category, Expense, ExpenseSplit, Group, GroupMember, LedgerTransaction, Settlement, User, Wallet,
)

MIN_EXPENSES = 200_000
MAX_EXPENSES = 500_000
DEFAULT_BATCH_SIZE = 5_000
GROUP_COUNT = 20
MEMBERS_PER_GROUP = 5
EXPENSE_MONTHS = 12
MAX_SEEDED_PAYMENT = Decimal("1000.00")
DATASET_NAMESPACE = uuid5(NAMESPACE_URL, "expense-sharing-wallet-service/benchmark")

EXPENSE_COPY = """
COPY expenses (
    id, group_id, paid_by_user_id, created_by_user_id, category_id, title,
    total_amount, split_type, expense_date
) FROM STDIN WITH (FORMAT CSV)
"""
SPLIT_COPY = """
COPY expense_splits (id, expense_id, user_id, amount) FROM STDIN WITH (FORMAT CSV)
"""
ANALYZE_TABLES = text(
    "ANALYZE expenses, expense_splits, settlements, ledger_transactions, "
    "groups, group_members, users, wallets, categories"
)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Seed benchmark data into the PostgreSQL database configured by DATABASE_URL."
    )
    parser.add_argument("--count", type=int, required=True, help="Number of expenses (200000-500000).")
    parser.add_argument(
        "--bulk-validate-fks", action="store_true",
        help="Empty benchmark tables only: lock both tables and rebuild their foreign keys before commit.",
    )
    parser.add_argument(
        "--batch-size", type=int, default=DEFAULT_BATCH_SIZE, help="Expenses per batch (default: 5000)."
    )
    parser.add_argument(
        "--seed-base",
        action="store_true",
        help="Initialize benchmark users, wallets, groups, and memberships.",
    )
    args = parser.parse_args(argv)
    if not MIN_EXPENSES <= args.count <= MAX_EXPENSES:
        parser.error("--count must be between 200000 and 500000.")
    if args.batch_size < 1:
        parser.error("--batch-size must be greater than zero.")
    return args


def _seed_base(connection: Connection, group_ids: list[UUID]) -> None:
    users, wallets, groups, memberships = [], [], [], []
    for group_number, group_id in enumerate(group_ids, start=1):
        for member_number in range(1, MEMBERS_PER_GROUP + 1):
            user_id = uuid5(DATASET_NAMESPACE, f"user:{group_number}:{member_number}")
            users.append({
                "id": user_id,
                "email": f"{user_id}@benchmark.example",
                "full_name": f"Benchmark {group_number} / {member_number}",
                "password_hash": "!benchmark-user",
            })
            wallets.append({"user_id": user_id, "balance": Decimal("0.00"), "currency": "VND"})
            memberships.append({
                "group_id": group_id,
                "user_id": user_id,
                "role": "ADMIN" if member_number == 1 else "MEMBER",
            })
            if member_number == 1:
                groups.append({
                    "id": group_id,
                    "name": f"Benchmark Group {group_number}",
                    "created_by": user_id,
                    "currency": "VND",
                })

    connection.execute(insert(User).on_conflict_do_nothing(index_elements=[User.id]), users)
    connection.execute(insert(Wallet).on_conflict_do_nothing(index_elements=[Wallet.user_id]), wallets)
    connection.execute(insert(Group).on_conflict_do_nothing(index_elements=[Group.id]), groups)
    connection.execute(
        insert(GroupMember).on_conflict_do_nothing(
            index_elements=[GroupMember.group_id, GroupMember.user_id]
        ),
        memberships,
    )


def _expense_month_windows(now: datetime) -> list[tuple[datetime, int]]:
    end = now.astimezone(timezone.utc).replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    windows = []
    for _ in range(EXPENSE_MONTHS):
        start = (end - timedelta(days=1)).replace(day=1)
        windows.append((start, (end - start).days * 86_400))
        end = start
    return list(reversed(windows))


def _benchmark_debts(connection: Connection, group_ids: list[UUID]):
    """Aggregate all benchmark groups in two queries, including earlier seed runs."""
    from app.services.group_balances_service import calculate_pairwise_net_debts

    expenses = defaultdict(list)
    payments = defaultdict(list)
    expense_pair = (Expense.group_id, ExpenseSplit.user_id, Expense.paid_by_user_id)
    payment_pair = (Settlement.group_id, Settlement.payer_user_id, Settlement.payee_user_id)
    for group_id, debtor, creditor, amount in connection.execute(
        select(*expense_pair, func.sum(ExpenseSplit.amount))
        .select_from(Expense)
        .join(ExpenseSplit, ExpenseSplit.expense_id == Expense.id)
        .where(Expense.group_id.in_(group_ids), ExpenseSplit.user_id != Expense.paid_by_user_id)
        .group_by(*expense_pair)
    ):
        expenses[group_id].append((debtor, creditor, amount))
    for group_id, payer, payee, amount in connection.execute(
        select(*payment_pair, func.sum(Settlement.amount))
        .where(Settlement.group_id.in_(group_ids))
        .group_by(*payment_pair)
    ):
        payments[group_id].append((payer, payee, amount))
    return {
        group_id: calculate_pairwise_net_debts(expenses[group_id], payments[group_id])
        for group_id in group_ids
    }


def _seed_settlements(
    connection: Connection, groups: list[tuple[UUID, list[UUID]]], rng: Random
) -> tuple[int, int]:
    from app.services.wallet_service import MAX_WALLET_BALANCE

    user_ids = sorted({user_id for _, members in groups for user_id in members})
    wallet_rows = connection.execute(
        select(Wallet.user_id, Wallet.id, Wallet.balance)
        .where(Wallet.user_id.in_(user_ids))
        .order_by(Wallet.user_id)
        .with_for_update()
    ).all()
    wallet_ids = {row.user_id: row.id for row in wallet_rows}
    balances = {row.user_id: row.balance for row in wallet_rows}
    if len(wallet_ids) != len(user_ids):
        raise ValueError("Benchmark members are missing wallets. Run again with --seed-base.")

    payments, ledger = [], []
    changed_users: set[UUID] = set()
    now = datetime.now(timezone.utc)

    def record_entry(
        user_id: UUID,
        transaction_type: str,
        amount: Decimal,
        after: Decimal,
        reference_id: UUID | None,
        created_at: datetime,
    ) -> None:
        ledger.append({
            "wallet_id": wallet_ids[user_id],
            "transaction_type": transaction_type,
            "amount": amount,
            "balance_before": balances[user_id],
            "balance_after": after,
            "reference_id": reference_id,
            "created_at": created_at,
        })
        balances[user_id] = after
        changed_users.add(user_id)

    debts = _benchmark_debts(connection, [group_id for group_id, _ in groups])
    for group_id, members in groups:
        eligible = [
            (payer, payee, amount) for payer, payee, amount in debts[group_id]
            if payer in members and payee in members and balances[payee] < MAX_WALLET_BALANCE
        ]
        if not eligible:
            continue
        payer, payee, debt = rng.choice(eligible)
        amount = min(debt, MAX_SEEDED_PAYMENT, MAX_WALLET_BALANCE - balances[payee])
        settlement_id = uuid4()
        settled_at = now + timedelta(microseconds=2 * len(payments) + 1)
        if balances[payer] < amount:
            record_entry(
                payer, "DEPOSIT", amount - balances[payer], amount, None,
                settled_at - timedelta(microseconds=1),
            )
        payments.append({
            "id": settlement_id,
            "group_id": group_id,
            "payer_user_id": payer,
            "payee_user_id": payee,
            "amount": amount,
            "note": "Benchmark settlement",
            "settled_at": settled_at,
        })
        record_entry(payer, "SETTLEMENT_OUT", amount, balances[payer] - amount, settlement_id, settled_at)
        record_entry(payee, "SETTLEMENT_IN", amount, balances[payee] + amount, settlement_id, settled_at)

    if payments:
        connection.execute(insert(Settlement), payments)
        connection.execute(insert(LedgerTransaction), ledger)
        last_settled_at = now + timedelta(microseconds=2 * len(payments) - 1)
        for user_id in sorted(changed_users):
            connection.execute(
                update(Wallet)
                .where(Wallet.id == wallet_ids[user_id])
                .values(balance=balances[user_id], updated_at=last_settled_at)
            )
    return len(payments), len(ledger)


def _record_id_prefix() -> int:
    # UUIDv8 dành cho dữ liệu giả lập: giữ variant RFC và chừa 24 bit cuối để ghi tuần tự vào B-tree.
    random_id = uuid4().int
    return (random_id & ~0xFFFFFF & ~(0xF << 76)) | (8 << 76)


def _batch_ranges(count: int, batch_size: int) -> Iterator[range]:
    for start in range(0, count, batch_size):
        yield range(start, min(start + batch_size, count))


def _expense_amounts(cents: int) -> tuple[Decimal, Decimal, Decimal]:
    total = Decimal(cents).scaleb(-2)
    participant = Decimal(cents // 2).scaleb(-2)
    return total, total - participant, participant


def seed_expenses(
    connection: Connection,
    count: int,
    batch_size: int,
    *,
    seed_base: bool,
    progress: Callable[[int, int], None] | None = None,
) -> tuple[int, int]:
    """Nạp khoản chi, phần chia và một tập giao dịch trong transaction của caller."""
    if connection.dialect.name != "postgresql" or connection.dialect.driver != "psycopg2":
        raise ValueError("The seeder requires PostgreSQL with the psycopg2 driver.")

    category_ids = connection.scalars(select(Category.id).order_by(Category.id)).all()
    if not category_ids:
        raise ValueError("No categories found. Run alembic upgrade head before seeding.")

    group_ids = [uuid5(DATASET_NAMESPACE, f"group:{number}") for number in range(1, GROUP_COUNT + 1)]
    if seed_base:
        _seed_base(connection, group_ids)

    members_by_group: dict[UUID, list[UUID]] = defaultdict(list)
    for group_id, user_id in connection.execute(
        select(GroupMember.group_id, GroupMember.user_id).where(GroupMember.group_id.in_(group_ids))
    ):
        members_by_group[group_id].append(user_id)
    eligible_groups = [(group, members) for group, members in members_by_group.items() if len(members) >= 2]
    if not eligible_groups:
        raise ValueError("No eligible benchmark groups. Run again with --seed-base.")

    rng = Random()
    month_windows = _expense_month_windows(datetime.now(timezone.utc))
    copy_groups = [(group_id.hex, [user_id.hex for user_id in members]) for group_id, members in eligible_groups]
    expense_prefix, split_prefix = _record_id_prefix(), _record_id_prefix()

    def prepare_batch(batch: range) -> tuple[StringIO, StringIO, StringIO]:
        # All fields are generated identifiers, numbers, timestamps or fixed ASCII labels.
        expenses, payer_rows, participant_rows = StringIO(), StringIO(), StringIO()
        for index in batch:
            group_id, members = rng.choice(copy_groups)
            payer_id, participant_id = rng.sample(members, 2)
            expense_id = f"{expense_prefix + index:032x}"
            amount, payer_share, participant_share = _expense_amounts(rng.randrange(100_000, 100_000_000))
            month_start, month_seconds = month_windows[index % len(month_windows)]
            expense_date = month_start + timedelta(seconds=rng.randrange(month_seconds))
            expenses.write(
                f"{expense_id},{group_id},{payer_id},{payer_id},{rng.choice(category_ids)},"
                f"Benchmark expense {index + 1},{amount},EQUAL,{expense_date}\n"
            )
            # The two contiguous ID ranges follow the order of the two split COPY calls.
            split_id = split_prefix + batch.start + index
            payer_rows.write(f"{split_id:032x},{expense_id},{payer_id},{payer_share}\n")
            participant_rows.write(
                f"{split_id + len(batch):032x},{expense_id},{participant_id},{participant_share}\n"
            )
        return expenses, payer_rows, participant_rows

    # Keep one batch ahead while PostgreSQL processes COPY on the caller's connection.
    batches = _batch_ranges(count, batch_size)
    with ThreadPoolExecutor(max_workers=1) as producer, connection.connection.cursor() as cursor:
        batch = next(batches, None)
        if batch is not None:
            pending = producer.submit(prepare_batch, batch)
        while batch is not None:
            buffers = pending.result()
            following = next(batches, None)
            if following is not None:
                pending = producer.submit(prepare_batch, following)
            for command, stream in zip((EXPENSE_COPY, SPLIT_COPY, SPLIT_COPY), buffers, strict=True):
                stream.seek(0)
                cursor.copy_expert(command, stream, size=256 * 1024)
            if progress is not None:
                progress(batch.stop, count)
            batch = following
    return _seed_settlements(connection, eligible_groups, rng)


@contextmanager
def _bulk_foreign_keys(connection: Connection) -> Iterator[None]:
    """Only used inside the CLI transaction. Any failure rolls back DDL and COPY together."""
    expected = {
        (model.__tablename__, fk.name)
        for model in (Expense, ExpenseSplit)
        for fk in model.__table__.foreign_key_constraints
    }
    with connection.connection.cursor() as cursor:
        cursor.execute("LOCK TABLE expenses, expense_splits IN ACCESS EXCLUSIVE MODE NOWAIT")
        cursor.execute("SELECT EXISTS (SELECT FROM expenses) OR EXISTS (SELECT FROM expense_splits)")
        if cursor.fetchone()[0]:
            raise ValueError("--bulk-validate-fks requires empty expenses and expense_splits tables.")

        # Preserve the database's actual ON DELETE actions and constraint definitions.
        cursor.execute("""
            SELECT rel.relname, fk.conname, pg_get_constraintdef(fk.oid)
            FROM pg_constraint AS fk JOIN pg_class AS rel ON rel.oid = fk.conrelid
            WHERE fk.conrelid IN ('expenses'::regclass, 'expense_splits'::regclass)
              AND fk.contype = 'f' AND fk.convalidated
            ORDER BY rel.relname, fk.conname
        """)
        definitions = cursor.fetchall()
        if {(table, name) for table, name, _ in definitions} != expected:
            raise ValueError("Unexpected foreign keys. Check the benchmark database migrations.")
        for table, name, _ in definitions:
            cursor.execute(sql.SQL("ALTER TABLE {} DROP CONSTRAINT {}").format(
                sql.Identifier(table), sql.Identifier(name),
            ))
        yield
        for table, name, definition in definitions:
            cursor.execute(sql.SQL("ALTER TABLE {} ADD CONSTRAINT {} {}").format(
                sql.Identifier(table), sql.Identifier(name), sql.SQL(definition),
            ))


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    from app.core.database import engine

    started = perf_counter()

    def log_progress(loaded: int, total: int) -> None:
        print(
            f"COPY progress: {loaded:,}/{total:,} expenses in {perf_counter() - started:.2f}s",
            flush=True,
        )

    try:
        with engine.begin() as connection:
            with _bulk_foreign_keys(connection) if args.bulk_validate_fks else nullcontext():
                payment_count, ledger_count = seed_expenses(
                    connection, args.count, args.batch_size, seed_base=args.seed_base,
                    progress=log_progress,
                )
    except ValueError as error:
        print(f"Error: {error}")
        return 1
    except (SQLAlchemyError, PsycopgError) as error:
        print(f"PostgreSQL error ({type(error).__name__}). Check the connection and migrations.")
        return 1
    elapsed = perf_counter() - started
    print(f"Inserted {args.count:,} expenses and {args.count * 2:,} splits in {elapsed:.2f}s.")
    print(f"Inserted {payment_count:,} settlements and {ledger_count:,} ledger entries.")
    try:
        with engine.begin() as connection:
            connection.execute(ANALYZE_TABLES)
    except SQLAlchemyError as error:
        print(f"Seed committed, but ANALYZE failed ({type(error).__name__}).")
        return 1
    print(f"ANALYZE complete. Total elapsed: {perf_counter() - started:.2f}s.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
