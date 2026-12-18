from __future__ import annotations

import logging
from datetime import datetime, timezone
from decimal import ROUND_HALF_UP, Decimal
from uuid import UUID

from pydantic import ValidationError
from redis import Redis
from redis.exceptions import RedisError
from sqlalchemy import BigInteger, DateTime, cast, func, select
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
    start_date = datetime(query.year, query.month, 1, tzinfo=timezone.utc)
    next_year, next_month = (
        (query.year + 1, 1) if query.month == 12 else (query.year, query.month + 1)
    )
    if next_year > datetime.max.year:
        # PostgreSQL có thể biểu diễn cận trên của tháng 12 năm 9999.
        end_date = cast("10000-01-01T00:00:00Z", DateTime(timezone=True))
    else:
        end_date = datetime(next_year, next_month, 1, tzinfo=timezone.utc)

    category_amount = func.sum(Expense.total_amount)
    category_count = func.count(Expense.id)
    stmt = (
        select(
            Expense.category_id,
            Category.name.label("category_name"),
            category_amount.label("amount"),
            category_count.label("expense_count"),
            func.sum(category_amount).over().label("total_amount"),
            cast(func.sum(category_count).over(), BigInteger).label("total_expenses_count"),
        )
        .select_from(Expense)
        .join(Category, Expense.category_id == Category.id)
        .where(
            Expense.group_id == group_id,
            Expense.expense_date >= start_date,
            Expense.expense_date < end_date,
        )
        .group_by(Expense.category_id, Category.name)
        .order_by(Expense.category_id)
    )
    rows = db.execute(stmt).all()
    total_amount = rows[0].total_amount if rows else Decimal("0.00")
    return MonthlyAnalyticsResponse(
        group_id=group_id,
        year=query.year,
        month=query.month,
        total_amount=total_amount,
        total_expenses_count=rows[0].total_expenses_count if rows else 0,
        categories=[
            MonthlyAnalyticsCategory(
                category_id=row.category_id,
                category_name=row.category_name,
                amount=row.amount,
                expense_count=row.expense_count,
                percentage=(row.amount * Decimal("100") / total_amount).quantize(
                    TWO_DECIMAL_PLACES, rounding=ROUND_HALF_UP
                ),
            )
            for row in rows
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
        redis_client.set(cache_key, report.model_dump_json(), ex=MONTHLY_ANALYTICS_TTL_SECONDS)
    except RedisError:
        logger.warning("Không thể lưu cache báo cáo tháng vào Redis.")
    return report, False
