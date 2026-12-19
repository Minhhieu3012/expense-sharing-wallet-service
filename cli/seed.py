"""Nạp dữ liệu chi tiêu giả lập cho benchmark PostgreSQL."""

from __future__ import annotations

import argparse
from collections import defaultdict
from csv import writer
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from io import StringIO
from random import Random
from time import perf_counter
from uuid import NAMESPACE_URL, UUID, uuid4, uuid5

from psycopg2 import Error as PsycopgError
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.engine import Connection
from sqlalchemy.exc import SQLAlchemyError

from app.models import Category, Group, GroupMember, User, Wallet

MIN_EXPENSES = 200_000
MAX_EXPENSES = 500_000
DEFAULT_BATCH_SIZE = 5_000
GROUP_COUNT = 20
MEMBERS_PER_GROUP = 5
DATASET_NAMESPACE = uuid5(NAMESPACE_URL, "expense-sharing-wallet-service/benchmark")

EXPENSE_COPY = """
COPY expenses (
    id, group_id, paid_by_user_id, created_by_user_id, category_id, title,
    total_amount, split_type, expense_date
) FROM STDIN WITH (FORMAT CSV)
"""
SPLIT_COPY = """
COPY expense_splits (expense_id, user_id, amount) FROM STDIN WITH (FORMAT CSV)
"""


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Seed benchmark data into the PostgreSQL database configured by DATABASE_URL."
    )
    parser.add_argument("--count", type=int, required=True, help="Number of expenses (200000-500000).")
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
                "email": f"group-{group_number}-member-{member_number}@benchmark.example",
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


def seed_expenses(connection: Connection, count: int, batch_size: int, *, seed_base: bool) -> None:
    """Nạp khoản chi và phần chia theo lô trong transaction của caller."""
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
    now = datetime.now(timezone.utc)
    with connection.connection.cursor() as cursor:
        for offset in range(0, count, batch_size):
            with StringIO() as expenses, StringIO() as splits:
                expense_rows, split_rows = writer(expenses), writer(splits)
                for index in range(offset, min(offset + batch_size, count)):
                    group_id, members = rng.choice(eligible_groups)
                    payer_id, participant_id = rng.sample(members, 2)
                    expense_id = uuid4()
                    amount = Decimal(rng.randrange(1_000, 1_000_000))
                    share = amount / 2
                    expense_date = now - timedelta(seconds=rng.randrange(365 * 86_400))
                    expense_rows.writerow((
                        expense_id, group_id, payer_id, payer_id, rng.choice(category_ids),
                        f"Benchmark expense {index + 1}", amount, "EQUAL", expense_date,
                    ))
                    split_rows.writerow((expense_id, payer_id, share))
                    split_rows.writerow((expense_id, participant_id, share))
                expenses.seek(0)
                splits.seek(0)
                cursor.copy_expert(EXPENSE_COPY, expenses)
                cursor.copy_expert(SPLIT_COPY, splits)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    from app.core.database import engine

    started = perf_counter()
    try:
        with engine.begin() as connection:
            seed_expenses(connection, args.count, args.batch_size, seed_base=args.seed_base)
    except ValueError as error:
        print(f"Error: {error}")
        return 1
    except (SQLAlchemyError, PsycopgError) as error:
        print(f"PostgreSQL error ({type(error).__name__}). Check the connection and migrations.")
        return 1
    elapsed = perf_counter() - started
    print(f"Inserted {args.count:,} expenses and {args.count * 2:,} splits in {elapsed:.2f}s.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
