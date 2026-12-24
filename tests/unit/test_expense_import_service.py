from unittest.mock import MagicMock, patch
from uuid import uuid4

from redis.exceptions import RedisError
from sqlalchemy.exc import SQLAlchemyError

from app.services.expense_import_service import import_expenses
from cli.expense_csv import REQUIRED_COLUMNS


def test_database_error_is_sanitized_and_cache_failure_preserves_success_count(tmp_path):
    group_id = uuid4()
    path = tmp_path / "expenses.csv"
    row = f"{group_id},Lunch,10.00,a@example.com,FOOD,2026-12-01,EQUAL,a@example.com\n"
    path.write_text(",".join(REQUIRED_COLUMNS) + "\n" + row * 3, encoding="utf-8")
    sessions = MagicMock()
    db = sessions.return_value.__enter__.return_value
    db.execute.return_value.all.return_value = [("a@example.com", uuid4())]
    db.scalar.return_value = 1
    cache = MagicMock()
    cache.delete.side_effect = RedisError("unavailable")
    with patch("app.services.expense_import_service.create_expense") as create:
        create.side_effect = [None, SQLAlchemyError("private SQL parameters"), None]
        report = import_expenses(path, sessions, cache)

    assert report.rows_read == 3 and report.succeeded == 2
    error, = report.errors
    assert error.line_number == 3 and "SQLAlchemyError" in error.reason
    assert "private SQL parameters" not in error.reason
    cache.delete.assert_called_once_with(f"analytics:group:{group_id}:monthly:2026:12")
    assert report.cache_error and "Redis" in report.cache_error
