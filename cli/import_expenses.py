"""Command line entry point for FR-13 expense CSV imports."""

import argparse
import sys
from pathlib import Path


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Nhập khoản chi từ tệp CSV UTF-8.")
    parser.add_argument("csv_path", type=Path, help="Đường dẫn tới tệp CSV.")
    parser.add_argument("--dry-run", action="store_true", help="Kiểm tra dữ liệu mà không ghi khoản chi.")
    args = parser.parse_args(argv)

    from app.core.database import SessionLocal
    from app.core.redis import get_redis
    from app.services.expense_import_service import import_expenses

    report = import_expenses(
        args.csv_path, SessionLocal, None if args.dry_run else get_redis(), dry_run=args.dry_run,
    )

    print("Kiểm tra CSV (dry-run)" if args.dry_run else "Kết quả nhập CSV")
    print(f"Tổng số dòng đọc: {report.rows_read}")
    print(f"Số dòng thành công: {report.succeeded}")
    print(f"Số dòng thất bại: {len(report.errors)}")
    for error in report.errors:
        print(f"Dòng {error.line_number}: {error.reason}")
    if report.file_error:
        print(f"Lỗi tệp CSV: {report.file_error}")
    if report.cache_error:
        print(f"Cảnh báo cache: {report.cache_error}")
    return int(bool(report.errors or report.file_error or report.cache_error))


if __name__ == "__main__":
    # Giữ nguyên tiếng Việt khi chuyển hướng báo cáo sang file trên Windows.
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
    raise SystemExit(main())
