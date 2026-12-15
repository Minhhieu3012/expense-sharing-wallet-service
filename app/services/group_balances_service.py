from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable
from decimal import Decimal
from itertools import chain
from uuid import UUID

from sqlalchemy import func, literal, select, union_all
from sqlalchemy.orm import Session, aliased

from app.models.expense import Expense, ExpenseSplit
from app.models.settlement import Settlement
from app.models.user import User
from app.schemas.group import GroupBalancesResponse, GroupDebtResponse, GroupDebtUserResponse
from app.services.authorization import require_group_member

DirectedAmount = tuple[UUID, UUID, Decimal]


def calculate_pairwise_net_debts(
    expense_totals: Iterable[DirectedAmount],
    settlement_totals: Iterable[DirectedAmount],
) -> list[DirectedAmount]:
    """Cấn trừ các khoản (người nợ, chủ nợ, số tiền) và sắp xếp theo hai ID."""
    net_by_pair: dict[tuple[UUID, UUID], Decimal] = defaultdict(Decimal)
    settlement_deltas = (
        (payer_id, payee_id, -amount) for payer_id, payee_id, amount in settlement_totals
    )
    for debtor_id, creditor_id, amount in chain(expense_totals, settlement_deltas):
        if debtor_id == creditor_id:
            continue
        # Dấu dương nghĩa là người có UUID nhỏ hơn đang nợ người còn lại.
        if debtor_id < creditor_id:
            net_by_pair[debtor_id, creditor_id] += amount
        else:
            net_by_pair[creditor_id, debtor_id] -= amount

    debts = []
    for (first_id, second_id), amount in net_by_pair.items():
        if amount > 0:
            debts.append((first_id, second_id, amount))
        elif amount < 0:
            debts.append((second_id, first_id, -amount))
    return sorted(debts, key=lambda debt: (debt[0], debt[1]))


def get_group_balances(
    db: Session, group_id: UUID, current_user_id: UUID
) -> GroupBalancesResponse:
    """Lấy công nợ của nhóm mà người dùng hiện tại là thành viên."""
    require_group_member(db, group_id, current_user_id)

    expenses = (
        select(
            ExpenseSplit.user_id.label("from_user_id"),
            Expense.paid_by_user_id.label("to_user_id"),
            func.sum(ExpenseSplit.amount).label("amount"),
            literal(False).label("is_settlement"),
        )
        .select_from(Expense)
        .join(ExpenseSplit, ExpenseSplit.expense_id == Expense.id)
        .where(Expense.group_id == group_id, ExpenseSplit.user_id != Expense.paid_by_user_id)
        .group_by(ExpenseSplit.user_id, Expense.paid_by_user_id)
    )
    settlements = (
        select(
            Settlement.payer_user_id,
            Settlement.payee_user_id,
            func.sum(Settlement.amount),
            literal(True),
        )
        .where(Settlement.group_id == group_id)
        .group_by(Settlement.payer_user_id, Settlement.payee_user_id)
    )
    totals = union_all(expenses, settlements).subquery()
    from_user = aliased(User)
    to_user = aliased(User)
    stmt = (
        select(
            totals.c.from_user_id,
            totals.c.to_user_id,
            totals.c.amount,
            totals.c.is_settlement,
            from_user.full_name,
            to_user.full_name,
        )
        .select_from(totals)
        .join(from_user, from_user.id == totals.c.from_user_id)
        .join(to_user, to_user.id == totals.c.to_user_id)
    )

    expense_totals: list[DirectedAmount] = []
    settlement_totals: list[DirectedAmount] = []
    names_by_user: dict[UUID, str] = {}
    for from_id, to_id, amount, is_settlement, from_name, to_name in db.execute(stmt):
        source_totals = settlement_totals if is_settlement else expense_totals
        source_totals.append((from_id, to_id, amount))
        names_by_user[from_id] = from_name
        names_by_user[to_id] = to_name

    return GroupBalancesResponse(
        group_id=group_id,
        debts=[
            GroupDebtResponse(
                from_user=GroupDebtUserResponse(id=from_id, full_name=names_by_user[from_id]),
                to_user=GroupDebtUserResponse(id=to_id, full_name=names_by_user[to_id]),
                amount=amount,
            )
            for from_id, to_id, amount in calculate_pairwise_net_debts(
                expense_totals, settlement_totals
            )
        ],
    )
