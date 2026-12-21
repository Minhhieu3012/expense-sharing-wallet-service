from __future__ import annotations

import logging
import uuid
from datetime import datetime, timezone

from redis import Redis
from redis.exceptions import RedisError
from sqlalchemy import func, select
from sqlalchemy.orm import Session, joinedload, selectinload

from app.core.exceptions import BadRequestException, NotFoundException
from app.models.category import Category
from app.models.expense import Expense, ExpenseSplit
from app.models.group import GroupMember
from app.models.user import User
from app.schemas.common import (
    DEFAULT_LIMIT,
    DEFAULT_PAGE,
    MAX_LIMIT,
    format_utc_datetime,
)
from app.schemas.expense import (
    ExpenseCategoryResponse,
    ExpenseCreateRequest,
    ExpenseListResponse,
    ExpensePaidByResponse,
    ExpenseResponse,
    ExpenseSplitResponse,
)
from app.services.authorization import require_group_member
from app.services.expense_splitter import (
    CalculatedSplit,
    SplitInput,
    SplitType,
    calculate_expense_splits,
)

logger = logging.getLogger(__name__)


def build_monthly_analytics_cache_key(
    group_id: uuid.UUID,
    year: int,
    month: int,
) -> str:
    """Sinh khóa Redis dùng chung khi đọc, ghi và vô hiệu hóa báo cáo tháng."""
    return f"analytics:group:{group_id}:monthly:{year}:{month:02d}"


def invalidate_monthly_analytics_cache(
    redis_client: Redis | None,
    *,
    group_id: uuid.UUID,
    expense_date: datetime,
) -> str | None:
    """Xóa khóa cache thống kê tháng tương ứng trên Redis ngay sau khi PostgreSQL commit thành công."""
    if redis_client is None:
        return None

    utc_date = (
        expense_date.replace(tzinfo=timezone.utc)
        if expense_date.tzinfo is None
        else expense_date.astimezone(timezone.utc)
    )
    cache_key = build_monthly_analytics_cache_key(
        group_id,
        utc_date.year,
        utc_date.month,
    )
    try:
        redis_client.delete(cache_key)
    except RedisError:
        # Giao dịch DB đã commit bền vững; ghi log cảnh báo để tránh trả 500
        # khiến client retry tạo trùng khoản chi bất biến (BR-07).
        logger.exception(
            "Không thể xóa khóa cache thống kê Redis '%s' sau khi tạo khoản chi.",
            cache_key,
        )
    return cache_key


def _prepare_expense(
    db: Session,
    group_id: uuid.UUID,
    created_by_user_id: uuid.UUID,
    payload: ExpenseCreateRequest,
) -> tuple[Category, dict[uuid.UUID, str], list[CalculatedSplit]]:
    # 1. Xác minh nhóm tồn tại (404) và người gọi đang là thành viên của nhóm (403 - chống IDOR).
    require_group_member(db, group_id, created_by_user_id)

    # 2. Xác minh danh mục chi tiêu tồn tại (404 Not Found).
    category = db.scalar(select(Category).where(Category.id == payload.category_id))
    if category is None:
        raise NotFoundException(
            message="Không tìm thấy danh mục chi tiêu.",
            code="CATEGORY_NOT_FOUND",
            details={"category_id": payload.category_id},
        )

    # 3. Xác minh cả paid_by_user_id lẫn toàn bộ user_id trong splits đều thuộc nhóm (1 truy vấn duy nhất).
    required_user_ids = {
        payload.paid_by_user_id,
        *(item.user_id for item in payload.splits),
    }
    member_rows = db.execute(
        select(User.id, User.full_name)
        .join(GroupMember, GroupMember.user_id == User.id)
        .where(
            GroupMember.group_id == group_id,
            GroupMember.user_id.in_(required_user_ids),
        )
    ).all()
    full_name_by_user_id: dict[uuid.UUID, str] = {
        uid: full_name for uid, full_name in member_rows
    }

    invalid_user_ids = sorted(
        str(uid) for uid in required_user_ids if uid not in full_name_by_user_id
    )
    if invalid_user_ids:
        raise BadRequestException(
            message="Người trả tiền và tất cả thành viên tham gia chia tiền phải là thành viên hiện tại của nhóm.",
            code="USERS_NOT_IN_GROUP",
            details={
                "group_id": str(group_id),
                "invalid_user_ids": invalid_user_ids,
            },
        )

    # 4. Gọi module tính chia tiền thuần túy (E2-T1) với created_by_user_id và paid_by_user_id.
    calculated_splits = calculate_expense_splits(
        total_amount=payload.total_amount,
        split_type=payload.split_type,
        splits=[
            SplitInput(
                user_id=item.user_id,
                amount=item.amount,
                percentage=item.percentage,
            )
            for item in payload.splits
        ],
        created_by_user_id=created_by_user_id,
        paid_by_user_id=payload.paid_by_user_id,
    )
    return category, full_name_by_user_id, calculated_splits


def validate_expense(
    db: Session,
    group_id: uuid.UUID,
    created_by_user_id: uuid.UUID,
    payload: ExpenseCreateRequest,
) -> None:
    """Kiểm tra quyền, tham chiếu và phần chia mà không ghi khoản chi."""
    _prepare_expense(db, group_id, created_by_user_id, payload)


def create_expense(
    db: Session,
    group_id: uuid.UUID,
    created_by_user_id: uuid.UUID,
    payload: ExpenseCreateRequest,
    redis_client: Redis | None = None,
) -> ExpenseResponse:
    """Ghi khoản chi và phần chia trong cùng transaction, rồi xóa cache nếu được truyền vào."""
    category, full_name_by_user_id, calculated_splits = _prepare_expense(
        db, group_id, created_by_user_id, payload,
    )

    # 5. Ghi đồng thời bản ghi expenses và toàn bộ expense_splits trong một Transaction duy nhất.
    try:
        expense = Expense(
            id=uuid.uuid4(),
            group_id=group_id,
            paid_by_user_id=payload.paid_by_user_id,
            created_by_user_id=created_by_user_id,
            category_id=category.id,
            title=payload.title,
            total_amount=payload.total_amount,
            split_type=payload.split_type.value,
            expense_date=payload.expense_date,
        )
        db.add(expense)
        # Flush trước để đảm bảo bản ghi expenses tồn tại cho FK fk_expense_splits_expense.
        db.flush()

        split_records = [
            ExpenseSplit(
                id=uuid.uuid4(),
                expense_id=expense.id,
                user_id=calc.user_id,
                amount=calc.amount,
                percentage=calc.percentage,
            )
            for calc in calculated_splits
        ]
        db.add_all(split_records)
        response = ExpenseResponse(
            id=expense.id,
            group_id=expense.group_id,
            title=expense.title,
            total_amount=expense.total_amount,
            split_type=SplitType(expense.split_type),
            paid_by=ExpensePaidByResponse(
                id=payload.paid_by_user_id,
                full_name=full_name_by_user_id[payload.paid_by_user_id],
            ),
            category=ExpenseCategoryResponse(id=category.id, name=category.name),
            splits=[
                ExpenseSplitResponse(
                    user_id=calc.user_id,
                    full_name=full_name_by_user_id[calc.user_id],
                    amount=calc.amount,
                    percentage=calc.percentage,
                )
                for calc in calculated_splits
            ],
            expense_date=expense.expense_date,
        )
        db.commit()
    except Exception:
        db.rollback()
        raise

    # 6. Cache Invalidation: chỉ xóa cache trên Redis SAU KHI PostgreSQL commit thành công.
    invalidate_monthly_analytics_cache(
        redis_client,
        group_id=group_id,
        expense_date=response.expense_date,
    )
    return response


def _normalize_filter_datetime(value: datetime) -> datetime:
    """Chuẩn hóa mốc thời gian lọc (from_date/to_date) về múi giờ UTC."""
    if value.tzinfo is None or value.utcoffset() is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def list_group_expenses(
    db: Session,
    group_id: uuid.UUID,
    current_user_id: uuid.UUID,
    *,
    user_id: uuid.UUID | None = None,
    category_id: int | None = None,
    from_date: datetime | None = None,
    to_date: datetime | None = None,
    page: int = DEFAULT_PAGE,
    limit: int = DEFAULT_LIMIT,
) -> ExpenseListResponse:
    """Truy vấn danh sách khoản chi của nhóm theo bộ lọc động, có phân trang và Eager Loading chống N+1 (FR-07, FR-08)."""
    # 1. Kiểm tra nhóm tồn tại (404) và current_user là thành viên nhóm (403 - chống IDOR).
    require_group_member(db, group_id, current_user_id)

    # 2. Kiểm tra hợp lệ tham số phân trang và khoảng thời gian lọc.
    if page < 1 or limit < 1 or limit > MAX_LIMIT:
        raise BadRequestException(
            message=f"Tham số phân trang không hợp lệ (page >= 1, 1 <= limit <= {MAX_LIMIT}).",
            code="INVALID_PAGINATION",
            details={"page": page, "limit": limit, "max_limit": MAX_LIMIT},
        )

    normalized_from_date = (
        _normalize_filter_datetime(from_date) if from_date is not None else None
    )
    normalized_to_date = (
        _normalize_filter_datetime(to_date) if to_date is not None else None
    )
    if (
        normalized_from_date is not None
        and normalized_to_date is not None
        and normalized_from_date > normalized_to_date
    ):
        raise BadRequestException(
            message="Thời điểm bắt đầu (from_date) không được lớn hơn thời điểm kết thúc (to_date).",
            code="INVALID_DATE_RANGE",
            details={
                "from_date": format_utc_datetime(normalized_from_date),
                "to_date": format_utc_datetime(normalized_to_date),
            },
        )

    # 3. Xây dựng điều kiện lọc động dùng chung cho cả truy vấn COUNT và SELECT.
    filters = [Expense.group_id == group_id]
    if user_id is not None:
        filters.append(Expense.paid_by_user_id == user_id)
    if category_id is not None:
        filters.append(Expense.category_id == category_id)
    if normalized_from_date is not None:
        filters.append(Expense.expense_date >= normalized_from_date)
    if normalized_to_date is not None:
        filters.append(Expense.expense_date <= normalized_to_date)

    # 4. Đếm tổng số bản ghi khớp bộ lọc để tính chính xác total_pages.
    count_stmt = select(func.count(Expense.id)).where(*filters)
    total_items = int(db.scalar(count_stmt) or 0)

    offset = (page - 1) * limit
    if total_items == 0 or offset >= total_items:
        return ExpenseListResponse.from_orm_expenses(
            [],
            page=page,
            limit=limit,
            total_items=total_items,
        )

    # 5. Eager Loading (joinedload N:1 + selectinload 1:N kèm joinedload user) để triệt tiêu N+1 Problem.
    # Sắp xếp giảm dần theo expense_date (khớp idx_expenses_group_date) kèm tie-breaker created_at DESC, id DESC
    # để đảm bảo thứ tự phân trang ổn định, không nhảy hay trùng bản ghi khi nhiều khoản chi cùng mốc thời gian.
    stmt = (
        select(Expense)
        .where(*filters)
        .options(
            joinedload(Expense.paid_by),
            joinedload(Expense.category),
            selectinload(Expense.splits).joinedload(ExpenseSplit.user),
        )
        .order_by(
            Expense.expense_date.desc(),
            Expense.created_at.desc(),
            Expense.id.desc(),
        )
        .limit(limit)
        .offset(offset)
    )
    expenses = list(db.scalars(stmt).all())

    return ExpenseListResponse.from_orm_expenses(
        expenses,
        page=page,
        limit=limit,
        total_items=total_items,
    )


__all__ = [
    "build_monthly_analytics_cache_key",
    "create_expense",
    "invalidate_monthly_analytics_cache",
    "list_group_expenses",
    "validate_expense",
]
