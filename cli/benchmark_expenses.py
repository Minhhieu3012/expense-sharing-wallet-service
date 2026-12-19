"""Explain the expense-list queries and time authenticated HTTP requests."""

from __future__ import annotations

import argparse
from collections.abc import Iterator
from datetime import timedelta
from math import ceil
from time import perf_counter
from uuid import uuid5

import httpx
from sqlalchemy import event, func, select
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from app.models import Expense
from cli.seed import DATASET_NAMESPACE


def _plan_nodes(node: dict) -> Iterator[dict]:
    yield node
    for child in node.get("Plans", ()):
        yield from _plan_nodes(child)


def _explain_queries(
    engine: Engine, group_id, user_id, filters, *, sequential_baseline: bool = False
) -> list[tuple[str, dict]]:
    from app.services.expense_service import list_group_expenses

    queries = []

    def capture(_conn, _cursor, statement, parameters, _context, _executemany):
        sql = " ".join(statement.lower().split())
        if "from expenses" in sql:
            queries.append((statement, parameters, "page" if " limit " in sql else "count"))

    with engine.connect() as connection, Session(bind=connection) as db:
        event.listen(connection, "before_cursor_execute", capture)
        try:
            result = list_group_expenses(db, group_id, user_id, **filters)
        finally:
            event.remove(connection, "before_cursor_execute", capture)
        if not result.items or {kind for _, _, kind in queries} != {"page", "count"}:
            raise ValueError("Expected nonempty data and both count/page queries. Run the seeder first.")
        if sequential_baseline:
            connection.exec_driver_sql("SET LOCAL enable_indexscan = off")
            connection.exec_driver_sql("SET LOCAL enable_indexonlyscan = off")
            connection.exec_driver_sql("SET LOCAL enable_bitmapscan = off")
        return [
            (kind, connection.exec_driver_sql(f"EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) {sql}", params).scalar_one()[0])
            for sql, params, kind in queries
        ]


def _print_plans(plans: list[tuple[str, dict]], expected_index: str) -> bool:
    page_uses_index = False
    has_expense_seq_scan = False
    for kind, plan in plans:
        root = plan["Plan"]
        nodes = list(_plan_nodes(root))
        scans = [
            f'{node["Node Type"]} on {node["Index Name"]}'
            for node in nodes if "Index Name" in node
        ]
        scans.extend(
            "Seq Scan on expenses"
            for node in nodes
            if node["Node Type"] == "Seq Scan" and node.get("Relation Name") == "expenses"
        )
        has_expense_seq_scan |= any(
            node["Node Type"] == "Seq Scan" and node.get("Relation Name") == "expenses"
            for node in nodes
        )
        if kind == "page":
            page_uses_index = any(
                node["Node Type"] in {"Index Scan", "Index Only Scan"}
                and node.get("Index Name") == expected_index
                for node in nodes
            )
        print(
            f'  {kind}: {plan["Execution Time"]:.3f} ms; '
            f'shared buffers hit={root.get("Shared Hit Blocks", 0)}, '
            f'read={root.get("Shared Read Blocks", 0)}; {", ".join(scans)}'
        )
    return page_uses_index and not has_expense_seq_scan


def _measure_http(client: httpx.Client, path: str, params: dict, warmup: int, count: int) -> float:
    samples = []
    for index in range(warmup + count):
        started = perf_counter()
        response = client.get(path, params=params)
        elapsed_ms = (perf_counter() - started) * 1000
        response.raise_for_status()
        if not response.json()["items"]:
            raise ValueError("Benchmark API returned no expenses for the selected filter.")
        if index >= warmup:
            samples.append(elapsed_ms)
    return sorted(samples)[ceil(0.95 * count) - 1]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", default="http://127.0.0.1:8000")
    parser.add_argument("--requests", type=int, default=100, help="Measured requests per filter.")
    parser.add_argument("--warmup", type=int, default=10)
    parser.add_argument(
        "--days", type=int, default=180, help="Length of the shared date filter (default: 180)."
    )
    parser.add_argument(
        "--compare-sequential", action="store_true",
        help="Also explain the same SQL with index scans disabled in the EXPLAIN transaction.",
    )
    args = parser.parse_args()
    if args.requests < 1 or args.warmup < 0:
        parser.error("--requests must be positive and --warmup cannot be negative.")
    if args.days < 1:
        parser.error("--days must be positive.")

    from app.core.database import engine
    from app.core.jwt import create_access_token

    group_id = uuid5(DATASET_NAMESPACE, "group:1")
    user_id = uuid5(DATASET_NAMESPACE, "user:1:1")
    with engine.connect() as connection:
        size = connection.scalar(select(func.count()).select_from(Expense))
        latest = connection.scalar(
            select(func.max(Expense.expense_date))
            .where(Expense.group_id == group_id, Expense.paid_by_user_id == user_id)
        )
    if size < 200_000 or latest is None:
        parser.error("Seed at least 200000 expenses and the benchmark members first.")

    period = {"from_date": latest - timedelta(days=args.days), "to_date": latest}
    params = {key: value.isoformat() for key, value in period.items()}
    path = f"/api/v1/groups/{group_id}/expenses"
    print(
        f"Dataset: {size:,} expenses; {args.days}-day window; limit 20; "
        f"{args.warmup} warmups and {args.requests} HTTP samples per filter."
    )
    passed = True
    try:
        with httpx.Client(
            base_url=args.base_url,
            headers={"Authorization": f"Bearer {create_access_token(user_id)}"},
            timeout=10,
        ) as client:
            for name, filters, expected_index in (
                ("Group + date", {}, "idx_expenses_group_date"),
                ("Group + payer + date", {"user_id": user_id}, "idx_expenses_paid_by_date"),
            ):
                print(name)
                query_filters = {**period, **filters}
                if args.compare_sequential:
                    print("  Baseline (index scans disabled for EXPLAIN):")
                    before = _explain_queries(
                        engine, group_id, user_id, query_filters, sequential_baseline=True
                    )
                    _print_plans(before, expected_index)
                    print("  After (default planner):")
                plans = _explain_queries(engine, group_id, user_id, query_filters)
                index_ok = _print_plans(plans, expected_index)
                p95 = _measure_http(client, path, {**params, **filters}, args.warmup, args.requests)
                print(f"  HTTP p95: {p95:.2f} ms; expected page index: {expected_index}; matched: {index_ok}")
                passed &= index_ok and p95 < 100
    except (ValueError, httpx.HTTPError) as error:
        print(f"Benchmark failed: {error}")
        return 1
    return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
