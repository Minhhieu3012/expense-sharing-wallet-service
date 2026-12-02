from __future__ import annotations

import uuid

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.exceptions import BadRequestException, NotFoundException
from app.models.category import Category
from app.models.expense import Expense, ExpenseSplit
from app.models.group import GroupMember
from app.models.user import User
from app.schemas.expense import (
    ExpenseCategoryResponse,
    ExpenseCreateRequest,
    ExpensePaidByResponse,
    ExpenseResponse,
    ExpenseSplitResponse,
)
from app.services.authorization import require_group_member
from app.services.expense_splitter import (
    SplitInput,
    SplitType,
    calculate_expense_splits,
)


def create_expense(
    db: Session,
    group_id: uuid.UUID,
    created_by_user_id: uuid.UUID,
    payload: ExpenseCreateRequest,
) -> ExpenseResponse:
    """Tạo khoản chi mới và toàn bộ bản ghi expense_splits trong một Database Transaction duy nhất."""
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
        db.commit()
    except Exception:
        db.rollback()
        raise

    return ExpenseResponse(
        id=expense.id,
        group_id=expense.group_id,
        title=expense.title,
        total_amount=expense.total_amount,
        split_type=SplitType(expense.split_type),
        paid_by=ExpensePaidByResponse(
            id=payload.paid_by_user_id,
            full_name=full_name_by_user_id[payload.paid_by_user_id],
        ),
        category=ExpenseCategoryResponse(
            id=category.id,
            name=category.name,
        ),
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


__all__ = ["create_expense"]
