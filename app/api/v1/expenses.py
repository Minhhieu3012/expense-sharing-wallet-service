from __future__ import annotations

import uuid
from datetime import datetime

from fastapi import APIRouter, Depends, Query, status
from redis import Redis
from sqlalchemy.orm import Session

from app.api.deps import get_current_user
from app.core.database import get_db
from app.core.redis import get_redis
from app.models.user import User
from app.schemas.common import DEFAULT_LIMIT, DEFAULT_PAGE, MAX_LIMIT
from app.schemas.expense import (
    ExpenseCreateRequest,
    ExpenseListResponse,
    ExpenseResponse,
)
from app.services.expense_service import create_expense, list_group_expenses

router = APIRouter(prefix="/groups/{group_id}/expenses", tags=["Expenses"])


@router.get(
    "",
    response_model=ExpenseListResponse,
    status_code=status.HTTP_200_OK,
    summary="Lấy danh sách khoản chi của nhóm theo bộ lọc động và phân trang",
)
def list_expenses_endpoint(
    group_id: uuid.UUID,
    user_id: uuid.UUID | None = Query(
        default=None,
        description="Lọc theo UUID người đã trả tiền (paid_by_user_id).",
    ),
    category_id: int | None = Query(
        default=None,
        gt=0,
        description="Lọc theo ID danh mục chi tiêu.",
    ),
    from_date: datetime | None = Query(
        default=None,
        description="Lọc các khoản chi từ thời điểm này (chuẩn ISO 8601 UTC, ví dụ: 2026-11-01T00:00:00Z).",
    ),
    to_date: datetime | None = Query(
        default=None,
        description="Lọc các khoản chi đến thời điểm này (chuẩn ISO 8601 UTC, ví dụ: 2026-11-30T23:59:59Z).",
    ),
    page: int = Query(
        default=DEFAULT_PAGE,
        ge=1,
        description="Số trang cần truy vấn (mặc định 1, tối thiểu 1).",
    ),
    limit: int = Query(
        default=DEFAULT_LIMIT,
        ge=1,
        le=MAX_LIMIT,
        description="Số lượng bản ghi mỗi trang (mặc định 20, tối đa 100).",
    ),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> ExpenseListResponse:
    """Truy vấn danh sách khoản chi của nhóm ([Auth: Bearer - Thành viên nhóm]) có lọc, phân trang và tối ưu N+1."""
    return list_group_expenses(
        db=db,
        group_id=group_id,
        current_user_id=current_user.id,
        user_id=user_id,
        category_id=category_id,
        from_date=from_date,
        to_date=to_date,
        page=page,
        limit=limit,
    )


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
