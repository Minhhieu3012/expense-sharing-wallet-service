"""Read expense CSV rows for the importer defined in FR-13."""

import csv
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from uuid import UUID

from pydantic import EmailStr, TypeAdapter, ValidationError

from app.core.enums import SplitType
from app.schemas.common import normalize_email
from app.schemas.expense import ExpenseCreateRequest, ExpenseSplitItemRequest

REQUIRED_COLUMNS = (
    "group_id",
    "title",
    "total_amount",
    "paid_by_email",
    "category_code",
    "expense_date",
    "split_type",
    "splits_detail",
)
EMAIL_ADAPTER = TypeAdapter(EmailStr)


@dataclass(frozen=True, slots=True)
class CsvExpenseSplit:
    email: str
    amount: Decimal | None = None
    percentage: Decimal | None = None


@dataclass(frozen=True, slots=True)
class CsvExpenseRow:
    line_number: int
    group_id: UUID
    title: str
    total_amount: Decimal
    paid_by_email: str
    category_code: str
    expense_date: datetime
    split_type: SplitType
    splits: tuple[CsvExpenseSplit, ...]


class ExpenseCsvError(ValueError):
    """Invalid CSV input with enough context to locate it in the source file."""


@dataclass(frozen=True, slots=True)
class CsvRowError:
    line_number: int
    reason: str


def _parse_email(value: str, field_name: str) -> str:
    try:
        return normalize_email(EMAIL_ADAPTER.validate_python(value.strip()))
    except ValidationError as exc:
        raise ValueError(f"{field_name} must contain a valid email address.") from exc


def _parse_splits(detail: str, split_type: SplitType) -> tuple[CsvExpenseSplit, ...]:
    splits = []
    for entry in detail.split(";"):
        email, separator, value = entry.partition(":")
        if split_type == SplitType.EQUAL and separator:
            raise ValueError("splits_detail for EQUAL must contain emails only.")
        if split_type != SplitType.EQUAL and (not separator or not value.strip()):
            raise ValueError(f"splits_detail for {split_type.value} requires email:value pairs.")

        email = _parse_email(email, "splits_detail")
        if split_type == SplitType.EXACT:
            split = CsvExpenseSplit(email, amount=ExpenseSplitItemRequest.parse_amount(value))
        elif split_type == SplitType.PERCENTAGE:
            split = CsvExpenseSplit(email, percentage=ExpenseSplitItemRequest.parse_percentage(value))
        else:
            split = CsvExpenseSplit(email)
        splits.append(split)
    return tuple(splits)


def _parse_row(row: dict[str, str], line_number: int) -> CsvExpenseRow:
    for column in REQUIRED_COLUMNS:
        if not row[column]:
            raise ValueError(f"{column} must not be empty.")

    try:
        group_id = UUID(row["group_id"])
    except ValueError as exc:
        raise ValueError("group_id must be a UUID.") from exc

    try:
        expense_date = datetime.fromisoformat(row["expense_date"])
    except ValueError as exc:
        raise ValueError("expense_date must be an ISO 8601 date or timestamp.") from exc
    if expense_date.tzinfo is None and len(row["expense_date"]) == 10:
        expense_date = expense_date.replace(tzinfo=timezone.utc)
    expense_date = ExpenseCreateRequest.ensure_utc_expense_date(expense_date)

    try:
        split_type = SplitType(row["split_type"].upper())
    except ValueError as exc:
        raise ValueError("split_type must be EQUAL, EXACT or PERCENTAGE.") from exc

    return CsvExpenseRow(
        line_number=line_number,
        group_id=group_id,
        title=row["title"],
        total_amount=ExpenseCreateRequest.parse_total_amount(row["total_amount"]),
        paid_by_email=_parse_email(row["paid_by_email"], "paid_by_email"),
        category_code=row["category_code"].upper(),
        expense_date=expense_date,
        split_type=split_type,
        splits=_parse_splits(row["splits_detail"], split_type),
    )


def iter_expense_records(path: str | Path) -> Iterator[CsvExpenseRow | CsvRowError]:
    """Stream records and report row errors without interrupting subsequent records."""
    with Path(path).open(encoding="utf-8-sig", newline="") as source:
        reader = csv.reader(source, strict=True)
        try:
            header = [column.strip().lower() for column in next(reader, [])]
            if len(set(header)) != len(header):
                raise ValueError("The header contains duplicate columns.")
            missing = [column for column in REQUIRED_COLUMNS if column not in header]
            if missing:
                raise ValueError(f"Missing required columns: {', '.join(missing)}.")
        except (csv.Error, ValueError) as exc:
            raise ExpenseCsvError(f"{path}:1: {exc}") from exc

        while True:
            line_number = reader.line_num + 1
            try:
                values = next(reader, None)
                if values is None:
                    return
                if not values:
                    continue
                if len(values) != len(header):
                    raise ValueError(f"Expected {len(header)} columns, got {len(values)}.")
                row = dict(zip(header, (value.strip() for value in values), strict=True))
                yield _parse_row(row, line_number)
            except UnicodeError as exc:
                raise ExpenseCsvError(f"{path}:{line_number}: Invalid UTF-8 input.") from exc
            except InvalidOperation:
                yield CsvRowError(line_number, "Decimal value exceeds supported precision.")
            except (csv.Error, ValueError, OverflowError) as exc:
                yield CsvRowError(line_number, str(exc))


def read_expense_rows(path: str | Path) -> Iterator[CsvExpenseRow]:
    """Yield parsed rows and raise on the first invalid record."""
    for record in iter_expense_records(path):
        if isinstance(record, CsvRowError):
            raise ExpenseCsvError(f"{path}:{record.line_number}: {record.reason}")
        yield record
