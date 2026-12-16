from __future__ import annotations

from datetime import datetime, timezone
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.exceptions import BadRequestException, NotFoundException
from app.models.settlement import Settlement
from app.models.user import User
from app.models.wallet import LedgerTransaction, Wallet
from app.schemas.common import format_money
from app.schemas.settlement import SettlementRequest, SettlementResponse
from app.services.authorization import get_group_membership, require_group_member
from app.services.group_balances_service import get_pairwise_net_debt
from app.services.wallet_service import MAX_WALLET_BALANCE


def validate_settlement(
    db: Session,
    group_id: UUID,
    *,
    current_user: User,
    payload: SettlementRequest,
) -> None:
    """Kiểm tra quyền và dư nợ trước khi thực hiện thanh toán."""
    _validate_participants(db, group_id, current_user.id, payload.payee_id)
    _validate_outstanding_debt(db, group_id, current_user.id, payload)


def _validate_participants(db: Session, group_id: UUID, payer_id: UUID, payee_id: UUID) -> None:
    require_group_member(db, group_id, payer_id)

    if payer_id == payee_id:
        raise BadRequestException(
            message="Không thể thanh toán công nợ cho chính mình.",
            code="SELF_SETTLEMENT",
        )
    if get_group_membership(db, group_id, payee_id) is None:
        raise BadRequestException(
            message="Người nhận thanh toán không thuộc nhóm chi tiêu này.",
            code="PAYEE_NOT_GROUP_MEMBER",
        )


def _validate_outstanding_debt(
    db: Session, group_id: UUID, payer_id: UUID, payload: SettlementRequest
) -> None:
    outstanding_debt = get_pairwise_net_debt(db, group_id, payer_id, payload.payee_id)
    if payload.amount > outstanding_debt:
        raise BadRequestException(
            message="Số tiền thanh toán vượt quá dư nợ hiện tại.",
            code="OVER_SETTLEMENT_AMOUNT",
            details={"outstanding_amount": format_money(outstanding_debt)},
        )


def settle_group_debt(
    db: Session,
    group_id: UUID,
    *,
    current_user: User,
    payload: SettlementRequest,
) -> SettlementResponse:
    """Thanh toán công nợ và ghi hai dòng sổ cái trong một transaction."""
    payer_id = current_user.id
    payee_id = payload.payee_id
    amount = payload.amount

    try:
        _validate_participants(db, group_id, payer_id, payee_id)
        sorted_ids = sorted([payer_id, payee_id])
        stmt = (
            select(Wallet)
            .where(Wallet.user_id.in_(sorted_ids))
            .order_by(Wallet.user_id.asc())
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        wallets = {wallet.user_id: wallet for wallet in db.scalars(stmt)}
        if len(wallets) != 2:
            raise NotFoundException(
                message="Không tìm thấy ví của người trả hoặc người nhận.",
                code="WALLET_NOT_FOUND",
            )
        payer_wallet = wallets[payer_id]
        payee_wallet = wallets[payee_id]

        # Một giao dịch chờ khóa phải đọc lại công nợ sau khi giao dịch trước đã commit.
        _validate_outstanding_debt(db, group_id, payer_id, payload)
        payer_before = payer_wallet.balance
        payee_before = payee_wallet.balance
        if payer_before < amount:
            raise BadRequestException(
                message="Số dư ví người trả không đủ để thanh toán.",
                code="INSUFFICIENT_BALANCE",
            )

        payer_after = payer_before - amount
        payee_after = payee_before + amount
        if payee_after > MAX_WALLET_BALANCE:
            raise BadRequestException(
                message="Số dư ví người nhận sau khi thanh toán vượt quá giới hạn.",
                code="WALLET_BALANCE_LIMIT_EXCEEDED",
            )

        settled_at = datetime.now(timezone.utc)
        payer_wallet.balance = payer_after
        payer_wallet.updated_at = settled_at
        payee_wallet.balance = payee_after
        payee_wallet.updated_at = settled_at
        settlement = Settlement(
            group_id=group_id,
            payer_user_id=payer_id,
            payee_user_id=payee_id,
            amount=amount,
            note=payload.note,
            settled_at=settled_at,
        )
        db.add(settlement)
        db.flush()

        db.add_all(
            [
                LedgerTransaction(
                    wallet_id=payer_wallet.id,
                    transaction_type="SETTLEMENT_OUT",
                    amount=amount,
                    balance_before=payer_before,
                    balance_after=payer_after,
                    reference_id=settlement.id,
                    reference_note=payload.note,
                    created_at=settled_at,
                ),
                LedgerTransaction(
                    wallet_id=payee_wallet.id,
                    transaction_type="SETTLEMENT_IN",
                    amount=amount,
                    balance_before=payee_before,
                    balance_after=payee_after,
                    reference_id=settlement.id,
                    reference_note=payload.note,
                    created_at=settled_at,
                ),
            ]
        )
        response = SettlementResponse(
            settlement_id=settlement.id,
            group_id=group_id,
            payer_user_id=payer_id,
            payee_user_id=payee_id,
            amount=amount,
            sender_new_balance=payer_after,
            settled_at=settled_at,
        )
        db.commit()
    except Exception:
        db.rollback()
        raise
    return response
