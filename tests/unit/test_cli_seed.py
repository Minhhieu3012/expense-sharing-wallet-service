import os
import subprocess
import sys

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
