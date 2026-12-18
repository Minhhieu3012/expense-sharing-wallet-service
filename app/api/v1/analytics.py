from __future__ import annotations

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Response, status
from redis import Redis
from sqlalchemy.orm import Session

from app.api.deps import get_current_user
from app.core.database import get_db
from app.core.redis import get_redis
from app.models.user import User
from app.schemas.analytics import MonthlyAnalyticsQuery, MonthlyAnalyticsResponse
from app.services.analytics_service import get_monthly_analytics

router = APIRouter(prefix="/groups/{group_id}/analytics", tags=["Analytics"])


@router.get(
    "/monthly",
    response_model=MonthlyAnalyticsResponse,
    status_code=status.HTTP_200_OK,
    summary="Xem tổng hợp chi tiêu nhóm theo tháng",
    responses={
        status.HTTP_403_FORBIDDEN: {"description": "Người gọi không thuộc nhóm"},
        status.HTTP_404_NOT_FOUND: {"description": "Không tìm thấy nhóm"},
    },
)
def get_monthly_analytics_endpoint(
    group_id: UUID,
    query: Annotated[MonthlyAnalyticsQuery, Query()],
    response: Response,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    redis_client: Redis = Depends(get_redis),
) -> MonthlyAnalyticsResponse:
    report, cache_hit = get_monthly_analytics(db, redis_client, group_id, current_user.id, query)
    response.headers["X-Cache-Status"] = "HIT" if cache_hit else "MISS"
    return report
