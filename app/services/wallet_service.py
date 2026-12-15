from __future__ import annotations

import uuid
from datetime import datetime, timezone
from decimal import Decimal
from typing import get_args

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.exceptions import BadRequestException, NotFoundException
from app.models.wallet import LedgerTransaction, Wallet
from app.schemas.common import DEFAULT_LIMIT, DEFAULT_PAGE, MAX_LIMIT
from app.schemas.wallet import (
    LedgerEntryResponse,
    LedgerListResponse,
    LedgerTransactionType,
    WalletResponse,
    WalletTopUpRequest,
    WalletTopUpResponse,
)


MAX_WALLET_BALANCE = Decimal("9999999999999.99")  # NUMERIC(15, 2)


def _get_wallet_for_user(
    db: Session, user_id: uuid.UUID, *, for_update: bool = False
) -> Wallet:
    stmt = select(Wallet).where(Wallet.user_id == user_id)
    if for_update:
        # Đọc lại số dư sau khi nhận khóa ngay cả khi ví đã có trong session.
        stmt = stmt.with_for_update().execution_options(populate_existing=True)
    wallet = db.scalar(stmt)
    if wallet is None:
        raise NotFoundException(
            message="Không tìm thấy ví cá nhân.",
            code="WALLET_NOT_FOUND",
        )
    return wallet


def get_personal_wallet(db: Session, current_user_id: uuid.UUID) -> WalletResponse:
    """Lấy thông tin ví của người dùng đã xác thực."""
    return WalletResponse.model_validate(_get_wallet_for_user(db, current_user_id))


def top_up_wallet(
    db: Session,
    current_user_id: uuid.UUID,
    payload: WalletTopUpRequest,
) -> WalletTopUpResponse:
    """Nạp tiền vào ví và ghi dòng DEPOSIT trong cùng một giao dịch."""
    try:
        wallet = _get_wallet_for_user(db, current_user_id, for_update=True)
        balance_before = wallet.balance
        balance_after = balance_before + payload.amount
        if balance_after > MAX_WALLET_BALANCE:
            raise BadRequestException(
                message="Số dư sau khi nạp vượt quá giới hạn của ví.",
                code="WALLET_BALANCE_LIMIT_EXCEEDED",
            )

        wallet.balance = balance_after
        wallet.updated_at = datetime.now(timezone.utc)
        ledger_entry = LedgerTransaction(
            wallet_id=wallet.id,
            transaction_type="DEPOSIT",
            amount=payload.amount,
            balance_before=balance_before,
            balance_after=balance_after,
            reference_note=payload.reference_note,
        )
        db.add(ledger_entry)
        db.flush()

        response = WalletTopUpResponse(
            wallet_id=wallet.id,
            user_id=wallet.user_id,
            balance=wallet.balance,
            currency=wallet.currency,
            updated_at=wallet.updated_at,
            ledger_entry_id=ledger_entry.id,
        )
        db.commit()
    except Exception:
        db.rollback()
        raise

    return response


def list_wallet_ledger(
    db: Session,
    current_user_id: uuid.UUID,
    *,
    transaction_type: LedgerTransactionType | None = None,
    page: int = DEFAULT_PAGE,
    limit: int = DEFAULT_LIMIT,
) -> LedgerListResponse:
    """Lấy lịch sử sổ cái của ví cá nhân theo loại giao dịch và phân trang."""
    wallet = _get_wallet_for_user(db, current_user_id)

    if page < 1 or limit < 1 or limit > MAX_LIMIT:
        raise BadRequestException(
            message=f"Tham số phân trang không hợp lệ (page >= 1, 1 <= limit <= {MAX_LIMIT}).",
            code="INVALID_PAGINATION",
            details={"page": page, "limit": limit, "max_limit": MAX_LIMIT},
        )

    filters = [LedgerTransaction.wallet_id == wallet.id]
    if transaction_type is not None:
        if transaction_type not in get_args(LedgerTransactionType):
            raise BadRequestException(
                message="Loại giao dịch sổ cái không hợp lệ.",
                code="INVALID_TRANSACTION_TYPE",
                details={"transaction_type": transaction_type},
            )
        filters.append(LedgerTransaction.transaction_type == transaction_type)

    count_stmt = select(func.count()).select_from(LedgerTransaction).where(*filters)
    total_items = db.scalar(count_stmt) or 0

    offset = (page - 1) * limit
    entries: list[LedgerEntryResponse] = []
    if offset < total_items:
        stmt = (
            select(LedgerTransaction)
            .where(*filters)
            .order_by(LedgerTransaction.created_at.desc(), LedgerTransaction.id.desc())
            .limit(limit)
            .offset(offset)
        )
        entries = [LedgerEntryResponse.model_validate(row) for row in db.scalars(stmt)]

    return LedgerListResponse.create(
        items=entries,
        page=page,
        limit=limit,
        total_items=total_items,
    )
