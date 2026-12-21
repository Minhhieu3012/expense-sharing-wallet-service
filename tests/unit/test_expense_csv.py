import csv
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

import pytest

from app.core.enums import SplitType
from cli.expense_csv import (
    REQUIRED_COLUMNS,
    CsvRowError,
    ExpenseCsvError,
    iter_expense_records,
    read_expense_rows,
)

GROUP_ID = "11111111-1111-4111-8111-111111111111"


def test_sample_has_the_required_header_and_all_three_split_modes():
    sample = Path(__file__).resolve().parents[2] / "sample_expenses.csv"
    with sample.open(encoding="utf-8", newline="") as source:
        assert tuple(next(csv.reader(source))) == REQUIRED_COLUMNS

    equal, exact, percentage = read_expense_rows(sample)

    assert [row.split_type for row in (equal, exact, percentage)] == list(SplitType)
    assert equal.title == "Ăn trưa, cả nhóm"
    assert equal.total_amount == Decimal("300000.01")
    assert [item.email for item in equal.splits] == [
        "an@example.com", "binh@example.com", "chi@example.com",
    ]
    assert all(item.amount is item.percentage is None for item in equal.splits)
    assert sum(item.amount for item in exact.splits) == exact.total_amount
    assert sum(item.percentage for item in percentage.splits) == Decimal("100.00")
    assert isinstance(exact.splits[0].amount, Decimal)
    assert isinstance(percentage.splits[0].percentage, Decimal)
    assert equal.expense_date == datetime(2026, 12, 1, 5, 30, tzinfo=timezone.utc)


def test_parser_normalizes_fields_from_utf8_bom_csv(tmp_path):
    path = tmp_path / "expenses.csv"
    with path.open("w", encoding="utf-8-sig", newline="") as target:
        writer = csv.writer(target)
        writer.writerow(REQUIRED_COLUMNS)
        writer.writerow([
            GROUP_ID, "  Cà phê  ", " 0.30 ", " AN@EXAMPLE.COM ", " food ",
            "2026-12-01", " exact ", " AN@EXAMPLE.COM : 0.10 ; B@EXAMPLE.COM : 0.20 ",
        ])

    row, = read_expense_rows(path)

    assert str(row.group_id) == GROUP_ID
    assert (row.title, row.paid_by_email, row.category_code) == ("Cà phê", "an@example.com", "FOOD")
    assert row.expense_date == datetime(2026, 12, 1, tzinfo=timezone.utc)
    assert row.total_amount == sum(item.amount for item in row.splits) == Decimal("0.30")
    assert row.splits[1].email == "b@example.com"


def test_parser_rejects_a_missing_required_column(tmp_path):
    path = tmp_path / "expenses.csv"
    path.write_text(",".join(REQUIRED_COLUMNS[:-1]), encoding="utf-8")

    with pytest.raises(ExpenseCsvError, match="expenses.csv:1: Missing required columns: splits_detail"):
        list(read_expense_rows(path))


def test_parser_reports_bad_email_and_short_record_then_resumes(tmp_path):
    path = tmp_path / "expenses.csv"
    with path.open("w", encoding="utf-8", newline="") as target:
        writer = csv.writer(target)
        writer.writerow(REQUIRED_COLUMNS)
        writer.writerow([
            GROUP_ID, "First\ncontinued", "10.00", "a@example.com", "FOOD",
            "2026-12-01", "EQUAL", "a@example.com",
        ])
        writer.writerow([
            GROUP_ID, "Bad email", "10.00", "a@example.com", "FOOD",
            "2026-12-01", "EQUAL", "missing-domain",
        ])
        writer.writerow([GROUP_ID, "Too few columns"])
        writer.writerow([
            GROUP_ID, "Last", "10.00", "a@example.com", "FOOD",
            "2026-12-01", "EXACT", "a@example.com:10.00",
        ])

    first, bad_email, short_record, last = iter_expense_records(path)

    assert first.line_number == 2 and first.title == "First\ncontinued"
    assert isinstance(bad_email, CsvRowError)
    assert bad_email.line_number == 4 and "valid email" in bad_email.reason
    assert isinstance(short_record, CsvRowError)
    assert short_record.line_number == 5 and "Expected 8 columns" in short_record.reason
    assert last.line_number == 6 and last.splits[0].amount == Decimal("10.00")


@pytest.mark.parametrize(
    ("mode", "detail"), [
        ("EQUAL", "a@example.com:10.00"),
        ("EXACT", "a@example.com:10.00;b@example.com"),
        ("EXACT", "a@example.com:0.001"),
        ("PERCENTAGE", "a@example.com:NaN"),
    ],
)
def test_parser_rejects_malformed_split_values_with_line_number(tmp_path, mode, detail):
    path = tmp_path / "expenses.csv"
    with path.open("w", encoding="utf-8", newline="") as target:
        writer = csv.writer(target)
        writer.writerow(REQUIRED_COLUMNS)
        writer.writerow([
            GROUP_ID, "Cà phê", "10.00", "a@example.com", "FOOD", "2026-12-01", mode, detail,
        ])

    with pytest.raises(ExpenseCsvError, match="expenses.csv:2:"):
        list(read_expense_rows(path))
