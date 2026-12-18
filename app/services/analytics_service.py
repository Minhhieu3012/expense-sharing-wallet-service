from __future__ import annotations

import logging
from calendar import monthrange
from datetime import datetime, timezone
from decimal import ROUND_HALF_UP, Decimal
from uuid import UUID

from pydantic import ValidationError
from redis import Redis
from redis.exceptions import RedisError
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models.category import Category
from app.models.expense import Expense
from app.schemas.analytics import (
    MonthlyAnalyticsCategory,
    MonthlyAnalyticsQuery,
    MonthlyAnalyticsResponse,
)
from app.schemas.common import TWO_DECIMAL_PLACES
from app.services.authorization import require_group_member
from app.services.expense_service import build_monthly_analytics_cache_key

MONTHLY_ANALYTICS_TTL_SECONDS = 900
logger = logging.getLogger(__name__)


def _summarize_month(
    db: Session, group_id: UUID, query: MonthlyAnalyticsQuery
) -> MonthlyAnalyticsResponse:
    last_day = monthrange(query.year, query.month)[1]
    start = datetime(query.year, query.month, 1, tzinfo=timezone.utc)
    end = start.replace(day=last_day, hour=23, minute=59, second=59, microsecond=999999)
    stmt = (
        select(Category.id, Category.name, func.sum(Expense.total_amount), func.count(Expense.id))
        .select_from(Expense)
        .join(Category, Expense.category_id == Category.id)
        .where(Expense.group_id == group_id, Expense.expense_date.between(start, end))
        .group_by(Category.id, Category.name)
        .order_by(Category.id)
    )
    rows = db.execute(stmt).all()
    total_amount = sum((amount for _, _, amount, _ in rows), Decimal("0.00"))
    return MonthlyAnalyticsResponse(
        group_id=group_id,
        year=query.year,
        month=query.month,
        total_amount=total_amount,
        total_expenses_count=sum(count for _, _, _, count in rows),
        categories=[
            MonthlyAnalyticsCategory(
                category_id=category_id,
                category_name=category_name,
                amount=amount,
                expense_count=count,
                percentage=(amount * Decimal("100") / total_amount).quantize(
                    TWO_DECIMAL_PLACES, rounding=ROUND_HALF_UP
                ),
            )
            for category_id, category_name, amount, count in rows
        ],
    )


def get_monthly_analytics(
    db: Session,
    redis_client: Redis,
    group_id: UUID,
    current_user_id: UUID,
    query: MonthlyAnalyticsQuery,
) -> tuple[MonthlyAnalyticsResponse, bool]:
    """Trả báo cáo và cờ cache HIT sau khi xác nhận quyền thành viên."""
    require_group_member(db, group_id, current_user_id)
    cache_key = build_monthly_analytics_cache_key(group_id, query.year, query.month)
    try:
        cached = redis_client.get(cache_key)
        if cached is not None:
            report = MonthlyAnalyticsResponse.model_validate_json(cached)
            if (report.group_id, report.year, report.month) == (group_id, query.year, query.month):
                return report, True
    except (RedisError, ValidationError):
        logger.warning("Không thể đọc cache báo cáo tháng từ Redis.")

    report = _summarize_month(db, group_id, query)
    try:
        redis_client.setex(cache_key, MONTHLY_ANALYTICS_TTL_SECONDS, report.model_dump_json())
    except RedisError:
        logger.warning("Không thể lưu cache báo cáo tháng vào Redis.")
    return report, False
