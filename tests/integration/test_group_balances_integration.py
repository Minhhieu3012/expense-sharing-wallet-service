import os
import subprocess
import sys
from datetime import datetime, timezone
from decimal import Decimal
from uuid import uuid4

from sqlalchemy import create_engine, event, select
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models.category import Category
from app.models.expense import Expense, ExpenseSplit
from app.models.group import Group, GroupMember
from app.models.settlement import Settlement
from app.models.user import User


def test_group_balances_reads_aggregates_and_user_names_with_one_data_query() -> None:
    from app.services.group_balances_service import get_group_balances

    subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        check=True,
        env={**os.environ, "ALEMBIC_DATABASE_URL": settings.TEST_DATABASE_URL},
    )
    engine = create_engine(settings.TEST_DATABASE_URL)
    try:
        with Session(engine) as db:
            alice_id, bob_id = uuid4(), uuid4()
            db.add_all(
                [
                    User(id=user_id, email=f"{user_id}@test.example", full_name=name, password_hash="unused")
                    for user_id, name in ((alice_id, "Alice"), (bob_id, "Bob"))
                ]
            )
            db.flush()
            group_id, other_group_id = uuid4(), uuid4()
            db.add_all(
                [
                    Group(id=current_group_id, name="Balances test", created_by=alice_id)
                    for current_group_id in (group_id, other_group_id)
                ]
            )
            db.flush()
            db.add(GroupMember(group_id=group_id, user_id=alice_id, role="ADMIN"))
            db.add(GroupMember(group_id=group_id, user_id=bob_id, role="MEMBER"))
            category_id = db.scalar(select(Category.id).where(Category.code == "FOOD"))
            assert category_id is not None
            for current_group_id, payer, debtor, amount in (
                (group_id, alice_id, bob_id, "10.25"),
                (group_id, alice_id, bob_id, "2.00"),
                (group_id, bob_id, alice_id, "3.00"),
                (other_group_id, alice_id, bob_id, "50.00"),
            ):
                expense = Expense(
                    group_id=current_group_id,
                    paid_by_user_id=payer,
                    created_by_user_id=payer,
                    category_id=category_id,
                    title="Balances test",
                    total_amount=Decimal(amount) + Decimal("1.00"),
                    split_type="EXACT",
                    expense_date=datetime.now(timezone.utc),
                    splits=[
                        ExpenseSplit(user_id=debtor, amount=Decimal(amount)),
                        ExpenseSplit(user_id=payer, amount=Decimal("1.00")),
                    ],
                )
                db.add(expense)
            db.add_all(
                [
                    Settlement(
                        group_id=current_group_id,
                        payer_user_id=bob_id,
                        payee_user_id=alice_id,
                        amount=Decimal(amount),
                    )
                    for current_group_id, amount in (
                        (group_id, "1.20"), (group_id, "0.05"), (other_group_id, "4.00")
                    )
                ]
            )
            db.flush()

            queries = []

            @event.listens_for(db, "do_orm_execute")
            def capture_query(state) -> None:
                queries.append(state.statement)

            response = get_group_balances(db, group_id, alice_id).model_dump(mode="json")

            assert response == {
                "group_id": str(group_id),
                "debts": [
                    {
                        "from_user": {"id": str(bob_id), "full_name": "Bob"},
                        "to_user": {"id": str(alice_id), "full_name": "Alice"},
                        "amount": "8.00",
                    }
                ],
            }
            assert len(queries) == 2  # Kiểm tra thành viên và lấy công nợ kèm thông tin người dùng.
    finally:
        engine.dispose()
