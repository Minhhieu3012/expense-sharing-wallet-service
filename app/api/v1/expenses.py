from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends, status
from redis import Redis
from sqlalchemy.orm import Session

from app.api.deps import get_current_user
from app.core.database import get_db
from app.core.redis import get_redis
from app.models.user import User
from app.schemas.expense import ExpenseCreateRequest, ExpenseResponse
from app.services.expense_service import create_expense

router = APIRouter(prefix="/groups/{group_id}/expenses", tags=["Expenses"])


@router.post(
    "",
    response_model=ExpenseResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Tạo khoản chi mới và tự động chia tiền theo chế độ EQUAL/EXACT/PERCENTAGE",
)
def create_expense_endpoint(
    group_id: uuid.UUID,
    payload: ExpenseCreateRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    redis_client: Redis = Depends(get_redis),
) -> ExpenseResponse:
    """Tạo khoản chi mới ([Auth: Bearer - Thành viên nhóm]), ghi ACID transaction và xóa cache Redis."""
    return create_expense(
        db=db,
        group_id=group_id,
        created_by_user_id=current_user.id,
        payload=payload,
        redis_client=redis_client,
    )
