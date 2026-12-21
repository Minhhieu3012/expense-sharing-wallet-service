"""Import expense CSV records through the regular expense service."""

import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from redis import Redis
from redis.exceptions import RedisError
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session

from app.core.exceptions import BadRequestException, NotFoundException
from app.models.category import Category
from app.models.user import User
from app.schemas.expense import ExpenseCreateRequest, ExpenseSplitItemRequest
from app.services.expense_service import (
    build_monthly_analytics_cache_key,
    create_expense,
    validate_expense,
)
from cli.expense_csv import CsvExpenseRow, CsvRowError, ExpenseCsvError, iter_expense_records

logger = logging.getLogger(__name__)


@dataclass
class ExpenseImportReport:
    succeeded: int = 0
    errors: list[CsvRowError] = field(default_factory=list)
    file_error: str | None = None
    cache_error: str | None = None

    @property
    def rows_read(self) -> int:
        return self.succeeded + len(self.errors)


def _resolve_expense(db: Session, row: CsvExpenseRow) -> ExpenseCreateRequest:
    emails = {row.paid_by_email, *(split.email for split in row.splits)}
    user_ids = dict(db.execute(select(User.email, User.id).where(User.email.in_(emails))).all())
    if missing := emails.difference(user_ids):
        raise BadRequestException(
            code="IMPORT_USER_NOT_FOUND",
            message=f"Không tìm thấy người dùng: {', '.join(sorted(missing))}.",
        )

    category_id = db.scalar(select(Category.id).where(Category.code == row.category_code))
    if category_id is None:
        raise NotFoundException(
            code="CATEGORY_NOT_FOUND",
            message=f"Không tìm thấy danh mục {row.category_code}.",
        )

    return ExpenseCreateRequest(
        title=row.title,
        total_amount=row.total_amount,
        paid_by_user_id=user_ids[row.paid_by_email],
        category_id=category_id,
        expense_date=row.expense_date,
        split_type=row.split_type,
        splits=[
            ExpenseSplitItemRequest(
                user_id=user_ids[split.email], amount=split.amount, percentage=split.percentage,
            )
            for split in row.splits
        ],
    )


def import_expenses(
    path: str | Path,
    session_factory: Callable[[], Session],
    redis_client: Redis | None,
    *,
    dry_run: bool = False,
) -> ExpenseImportReport:
    """Validate or commit each row independently, then invalidate committed group-months."""
    report = ExpenseImportReport()
    affected_keys: set[str] = set()
    try:
        for record in iter_expense_records(path):
            if isinstance(record, CsvRowError):
                report.errors.append(record)
                continue

            try:
                # Each session owns its transaction. Closing it rolls back failed lookups or validation.
                with session_factory() as db:
                    payload = _resolve_expense(db, record)
                    # FR-13 identifies the payer, who is also the creator for CSV imports.
                    if dry_run:
                        validate_expense(db, record.group_id, payload.paid_by_user_id, payload)
                    else:
                        create_expense(db, record.group_id, payload.paid_by_user_id, payload)

                report.succeeded += 1
                if not dry_run:
                    affected_keys.add(build_monthly_analytics_cache_key(
                        record.group_id, record.expense_date.year, record.expense_date.month,
                    ))
            except IntegrityError as exc:
                constraint = getattr(getattr(exc.orig, "diag", None), "constraint_name", None)
                reason = f"Vi phạm ràng buộc PostgreSQL ({constraint or 'IntegrityError'})."
                report.errors.append(CsvRowError(record.line_number, reason))
            except SQLAlchemyError as exc:
                report.errors.append(CsvRowError(record.line_number, f"Lỗi cơ sở dữ liệu ({type(exc).__name__})."))
            except Exception as exc:
                report.errors.append(CsvRowError(record.line_number, str(exc) or type(exc).__name__))
    except (ExpenseCsvError, OSError) as exc:
        report.file_error = str(exc)
    finally:
        if affected_keys and redis_client is not None:
            try:
                redis_client.delete(*sorted(affected_keys))
            except RedisError:
                logger.warning("Không thể xóa cache cho %d tháng đã nhập.", len(affected_keys))
                report.cache_error = "Khoản chi đã được lưu nhưng Redis chưa xóa được cache báo cáo."
    return report
