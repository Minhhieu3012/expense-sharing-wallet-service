from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable
from decimal import Decimal
from itertools import chain
from uuid import UUID

from sqlalchemy import func, literal, or_, select, union_all
from sqlalchemy.orm import Session, aliased
from sqlalchemy.sql.selectable import Subquery

from app.models.expense import Expense, ExpenseSplit
from app.models.settlement import Settlement
from app.models.user import User
from app.schemas.group import GroupBalancesResponse, GroupDebtResponse, GroupDebtUserResponse
from app.services.authorization import require_group_member

DirectedAmount = tuple[UUID, UUID, Decimal]
DirectedTotal = tuple[UUID, UUID, Decimal, bool]
ZERO = Decimal("0.00")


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


def _group_debt_totals(
    group_id: UUID, members: tuple[UUID, ...] = ()
) -> Subquery:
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
        .where(
            Settlement.group_id == group_id,
            Settlement.payer_user_id != Settlement.payee_user_id,
        )
        .group_by(Settlement.payer_user_id, Settlement.payee_user_id)
    )
    if len(members) == 1:
        user_id = members[0]
        expenses = expenses.where(
            or_(ExpenseSplit.user_id == user_id, Expense.paid_by_user_id == user_id)
        )
        settlements = settlements.where(
            or_(Settlement.payer_user_id == user_id, Settlement.payee_user_id == user_id)
        )
    elif members:
        expenses = expenses.where(
            ExpenseSplit.user_id.in_(members), Expense.paid_by_user_id.in_(members)
        )
        settlements = settlements.where(
            Settlement.payer_user_id.in_(members), Settlement.payee_user_id.in_(members)
        )
    return union_all(expenses, settlements).subquery()


def _net_debts_from_totals(totals: Iterable[DirectedTotal]) -> list[DirectedAmount]:
    expenses: list[DirectedAmount] = []
    settlements: list[DirectedAmount] = []
    for from_id, to_id, amount, is_settlement in totals:
        entries = settlements if is_settlement else expenses
        entries.append((from_id, to_id, amount))
    return calculate_pairwise_net_debts(expenses, settlements)


def get_pairwise_net_debt(db: Session, group_id: UUID, payer_id: UUID, payee_id: UUID) -> Decimal:
    """Trả dư nợ có thể thanh toán từ payer sang payee, hoặc 0.00."""
    if payer_id == payee_id:
        return ZERO
    totals = _group_debt_totals(group_id, (payer_id, payee_id))
    debts = _net_debts_from_totals(db.execute(select(totals)).all())
    return next(
        (amount for debtor, creditor, amount in debts if (debtor, creditor) == (payer_id, payee_id)),
        ZERO,
    )


def get_member_unsettled_pairwise_debts(
    db: Session, group_id: UUID, user_id: UUID
) -> list[tuple[UUID, Decimal]]:
    """Trả các khoản liên quan thành viên. Dương là khoản được trả, âm là khoản phải trả."""
    totals = _group_debt_totals(group_id, (user_id,))
    debts = _net_debts_from_totals(db.execute(select(totals)).all())
    return [
        (debtor, amount) if creditor == user_id else (creditor, -amount)
        for debtor, creditor, amount in debts
    ]


def get_group_balances(
    db: Session, group_id: UUID, current_user_id: UUID
) -> GroupBalancesResponse:
    """Lấy công nợ của nhóm mà người dùng hiện tại là thành viên."""
    require_group_member(db, group_id, current_user_id)

    totals = _group_debt_totals(group_id)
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

    directed_totals: list[DirectedTotal] = []
    names_by_user: dict[UUID, str] = {}
    for from_id, to_id, amount, is_settlement, from_name, to_name in db.execute(stmt):
        directed_totals.append((from_id, to_id, amount, is_settlement))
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
            for from_id, to_id, amount in _net_debts_from_totals(directed_totals)
        ],
    )
