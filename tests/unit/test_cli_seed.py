import os
import subprocess
import sys
from datetime import datetime, timezone
from itertools import pairwise
from uuid import UUID

import pytest


def test_cli_defaults_to_five_thousand_expenses_per_batch():
    from cli.seed import parse_args

    options = parse_args(["--count", "200000", "--seed-base"])

    assert options.count == 200_000
    assert options.batch_size == 5_000
    assert options.seed_base is True
    assert parse_args(["--count", "500000", "--batch-size", "3000"]).batch_size == 3_000


@pytest.mark.parametrize(
    "args",
    [
        [],
        ["--count", "199999"],
        ["--count", "500001"],
        ["--count", "200000", "--batch-size", "0"],
    ],
)
def test_cli_rejects_out_of_range_arguments(args):
    from cli.seed import parse_args

    with pytest.raises(SystemExit) as error:
        parse_args(args)
    assert error.value.code == 2


def test_cli_help_can_be_printed_on_a_windows_legacy_console():
    result = subprocess.run(
        [sys.executable, "-B", "-m", "cli.seed", "--help"],
        env={**os.environ, "PYTHONIOENCODING": "cp1252"},
        capture_output=True,
        text=True,
        check=True,
    )

    assert "--count" in result.stdout
    assert "--batch-size" in result.stdout
    assert "--seed-base" in result.stdout


def test_expense_month_windows_cover_twelve_completed_utc_months():
    from cli.seed import _expense_month_windows

    now = datetime(2028, 3, 20, 12, tzinfo=timezone.utc)
    windows = _expense_month_windows(now)

    assert len(windows) == 12
    assert windows[0][0] == datetime(2027, 3, 1, tzinfo=timezone.utc)
    assert windows[-1] == (datetime(2028, 2, 1, tzinfo=timezone.utc), 29 * 86_400)
    assert all(start.day == 1 and start.hour == 0 for start, _ in windows)


def test_benchmark_record_ids_are_ordered_in_each_insert_stream():
    from cli.seed import _record_id_prefix

    first = _record_id_prefix()
    second = _record_id_prefix()
    ids = [UUID(int=first + index) for index in (0, 4999, 5000, 199999)]
    assert all(left < right for left, right in pairwise(ids))
    assert UUID(int=second) not in ids
    assert all(identifier.version == 8 for identifier in ids)
