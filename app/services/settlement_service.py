from __future__ import annotations

from uuid import UUID

from sqlalchemy.orm import Session

from app.core.exceptions import BadRequestException
from app.models.user import User
from app.schemas.common import format_money
from app.schemas.settlement import SettlementRequest
from app.services.authorization import get_group_membership, require_group_member
from app.services.group_balances_service import get_pairwise_net_debt


def validate_settlement(
    db: Session,
    group_id: UUID,
    *,
    current_user: User,
    payload: SettlementRequest,
) -> None:
    """Kiểm tra quyền và dư nợ trước khi thực hiện thanh toán."""
    payer_id = current_user.id
    require_group_member(db, group_id, payer_id)

    if payer_id == payload.payee_id:
        raise BadRequestException(
            message="Không thể thanh toán công nợ cho chính mình.",
            code="SELF_SETTLEMENT",
        )
    if get_group_membership(db, group_id, payload.payee_id) is None:
        raise BadRequestException(
            message="Người nhận thanh toán không thuộc nhóm chi tiêu này.",
            code="PAYEE_NOT_GROUP_MEMBER",
        )

    outstanding_debt = get_pairwise_net_debt(db, group_id, payer_id, payload.payee_id)
    if payload.amount > outstanding_debt:
        raise BadRequestException(
            message="Số tiền thanh toán vượt quá dư nợ hiện tại.",
            code="OVER_SETTLEMENT_AMOUNT",
            details={"outstanding_amount": format_money(outstanding_debt)},
        )
