from fastapi import APIRouter, Depends, Query, status
from sqlalchemy.orm import Session

from app.api.deps import get_current_user
from app.core.database import get_db
from app.models.user import User
from app.schemas.common import DEFAULT_LIMIT, DEFAULT_PAGE, MAX_LIMIT
from app.schemas.wallet import (
    LedgerListResponse,
    LedgerTransactionType,
    WalletResponse,
    WalletTopUpRequest,
    WalletTopUpResponse,
)
from app.services.wallet_service import get_personal_wallet, list_wallet_ledger, top_up_wallet

router = APIRouter(prefix="/wallets", tags=["Wallets"])


@router.get(
    "/me",
    response_model=WalletResponse,
    status_code=status.HTTP_200_OK,
    summary="Xem thông tin ví cá nhân",
)
def get_personal_wallet_endpoint(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> WalletResponse:
    return get_personal_wallet(db=db, current_user_id=current_user.id)


@router.post(
    "/top-up",
    response_model=WalletTopUpResponse,
    status_code=status.HTTP_200_OK,
    summary="Nạp tiền giả lập vào ví cá nhân",
)
def top_up_wallet_endpoint(
    payload: WalletTopUpRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> WalletTopUpResponse:
    return top_up_wallet(db=db, current_user_id=current_user.id, payload=payload)


@router.get(
    "/me/ledger",
    response_model=LedgerListResponse,
    status_code=status.HTTP_200_OK,
    summary="Tra cứu lịch sử sổ cái cá nhân",
)
def list_wallet_ledger_endpoint(
    page: int = Query(default=DEFAULT_PAGE, ge=1),
    limit: int = Query(default=DEFAULT_LIMIT, ge=1, le=MAX_LIMIT),
    transaction_type: LedgerTransactionType | None = Query(default=None),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> LedgerListResponse:
    return list_wallet_ledger(
        db=db,
        current_user_id=current_user.id,
        page=page,
        limit=limit,
        transaction_type=transaction_type,
    )
