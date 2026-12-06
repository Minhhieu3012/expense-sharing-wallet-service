import logging
import os
import subprocess
import sys
import uuid
from collections.abc import Generator
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, delete, event, select
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import settings
from app.core.database import get_db
from app.main import app
from app.models import (
    Category,
    Expense,
    ExpenseSplit,
    Group,
    GroupMember,
    Settlement,
    User,
    Wallet,
)

TEST_EMAIL_DOMAIN = "@expense-list-test.example.com"
SEED_BASE_TIME = datetime(2026, 11, 1, 10, 0, 0, tzinfo=timezone.utc)
SEED_EXPENSE_COUNT = 25


def _cleanup_test_data(engine: Engine) -> None:
    """Dọn sạch dữ liệu test theo đúng thứ tự khóa ngoại ON DELETE RESTRICT."""
    with Session(engine) as session:
        user_ids = list(
            session.scalars(
                select(User.id).where(User.email.like(f"%{TEST_EMAIL_DOMAIN}"))
            ).all()
        )
        if not user_ids:
            return

        group_ids = list(
            session.scalars(
                select(Group.id).where(Group.created_by.in_(user_ids))
            ).all()
        )

        if group_ids:
            expense_ids = list(
                session.scalars(
                    select(Expense.id).where(Expense.group_id.in_(group_ids))
                ).all()
            )
            if expense_ids:
                session.execute(
                    delete(ExpenseSplit).where(ExpenseSplit.expense_id.in_(expense_ids))
                )
                session.execute(delete(Expense).where(Expense.id.in_(expense_ids)))

            session.execute(
                delete(Settlement).where(Settlement.group_id.in_(group_ids))
            )
            session.execute(
                delete(GroupMember).where(GroupMember.group_id.in_(group_ids))
            )
            session.execute(delete(Group).where(Group.id.in_(group_ids)))

        session.execute(delete(GroupMember).where(GroupMember.user_id.in_(user_ids)))
        session.execute(delete(Wallet).where(Wallet.user_id.in_(user_ids)))
        session.execute(delete(User).where(User.id.in_(user_ids)))
        session.commit()


@contextmanager
def count_sql_queries(engine: Engine) -> Generator[list[str], None, None]:
    """Gắn SQLAlchemy event listener (before_cursor_execute) để đếm chính xác mọi câu lệnh SQL phát sinh."""
    executed_statements: list[str] = []

    def _before_cursor_execute(
        _conn: Any,
        _cursor: Any,
        statement: str,
        _parameters: Any,
        _context: Any,
        _executemany: bool,
    ) -> None:
        executed_statements.append(statement)

    event.listen(engine, "before_cursor_execute", _before_cursor_execute)
    try:
        yield executed_statements
    finally:
        event.remove(engine, "before_cursor_execute", _before_cursor_execute)


@pytest.fixture(scope="module")
def migrated_list_test_engine() -> Generator[Engine, None, None]:
    """Đảm bảo expense_test_db đã chạy đủ migrations và hỗ trợ bật SQL_ECHO=True qua env."""
    env = os.environ.copy()
    env["ALEMBIC_DATABASE_URL"] = settings.TEST_DATABASE_URL

    subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        check=True,
        env=env,
    )

    sql_echo = os.getenv("SQL_ECHO", str(settings.SQL_ECHO)).strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }
    engine = create_engine(
        settings.TEST_DATABASE_URL,
        echo=sql_echo,
        pool_pre_ping=True,
    )
    yield engine
    engine.dispose()


@pytest.fixture()
def expense_list_test_env(
    migrated_list_test_engine: Engine,
) -> Generator[tuple[TestClient, Engine], None, None]:
    """Ghi đè get_db sang expense_test_db và dọn sạch dữ liệu sau mỗi test."""
    _cleanup_test_data(migrated_list_test_engine)

    test_session_local = sessionmaker(
        bind=migrated_list_test_engine,
        autocommit=False,
        autoflush=False,
        expire_on_commit=False,
    )

    def override_get_db() -> Generator[Session, None, None]:
        db = test_session_local()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = override_get_db
    with TestClient(app) as client:
        try:
            yield client, migrated_list_test_engine
        finally:
            app.dependency_overrides.clear()
            _cleanup_test_data(migrated_list_test_engine)


def _register_and_login(
    client: TestClient,
    *,
    prefix: str,
    full_name: str,
    password: str = "StrongPassword@123",
) -> dict[str, Any]:
    email = f"{prefix}{TEST_EMAIL_DOMAIN}"
    reg_res = client.post(
        "/api/v1/auth/register",
        json={"email": email, "password": password, "full_name": full_name},
    )
    assert reg_res.status_code == 201
    user_id = reg_res.json()["user"]["id"]

    login_res = client.post(
        "/api/v1/auth/login",
        json={"email": email, "password": password},
    )
    assert login_res.status_code == 200
    return {
        "id": user_id,
        "email": email,
        "full_name": full_name,
        "headers": {"Authorization": f"Bearer {login_res.json()['access_token']}"},
    }


def _seed_group_with_expenses(
    client: TestClient,
    engine: Engine,
    *,
    prefix: str,
    expense_count: int = 25,
) -> tuple[str, dict[str, Any], dict[str, Any], dict[str, Any], list[int]]:
    alice = _register_and_login(client, prefix=f"{prefix}.alice", full_name="Nguyễn Văn A")
    bob = _register_and_login(client, prefix=f"{prefix}.bob", full_name="Trần Thị B")
    charlie = _register_and_login(client, prefix=f"{prefix}.charlie", full_name="Lê Văn C")

    grp_res = client.post(
        "/api/v1/groups",
        json={"name": f"Nhóm kiểm chứng N+1 {prefix}", "currency": "VND"},
        headers=alice["headers"],
    )
    assert grp_res.status_code == 201
    group_id = grp_res.json()["id"]

    for member in (bob, charlie):
        add_res = client.post(
            f"/api/v1/groups/{group_id}/members",
            json={"email": member["email"]},
            headers=alice["headers"],
        )
        assert add_res.status_code == 201

    members = [alice, bob, charlie]
    base_time = SEED_BASE_TIME

    with Session(engine) as session:
        category_ids = list(
            session.scalars(select(Category.id).order_by(Category.id.asc())).all()
        )
        assert len(category_ids) >= 3

        expenses_to_insert: list[Expense] = []
        splits_to_insert: list[ExpenseSplit] = []

        for idx in range(expense_count):
            payer = members[idx % len(members)]
            cat_id = category_ids[idx % len(category_ids)]
            exp_id = uuid.uuid4()
            expenses_to_insert.append(
                Expense(
                    id=exp_id,
                    group_id=uuid.UUID(group_id),
                    paid_by_user_id=uuid.UUID(payer["id"]),
                    created_by_user_id=uuid.UUID(alice["id"]),
                    category_id=cat_id,
                    title=f"Khoản chi #{idx + 1:02d}",
                    total_amount=Decimal("300000.00"),
                    split_type="EQUAL",
                    expense_date=base_time + timedelta(hours=idx),
                )
            )
            for member in members:
                splits_to_insert.append(
                    ExpenseSplit(
                        id=uuid.uuid4(),
                        expense_id=exp_id,
                        user_id=uuid.UUID(member["id"]),
                        amount=Decimal("100000.00"),
                        percentage=None,
                    )
                )

        session.add_all(expenses_to_insert)
        session.flush()
        session.add_all(splits_to_insert)
        session.commit()

    return group_id, alice, bob, charlie, category_ids


def test_get_expenses_eliminates_n_plus_1_with_constant_sql_query_count(
    expense_list_test_env: tuple[TestClient, Engine],
) -> None:
    """Chứng minh tổng số câu SQL phát sinh là hằng số cố định (5 câu: auth + member + count + expenses+N:1 + splits+user)
    bất kể limit=1, 5, 20 hay 25 (không phát sinh N+1 query theo số bản ghi).
    """
    client, engine = expense_list_test_env
    group_id, alice, _bob, _charlie, _cat_ids = _seed_group_with_expenses(
        client,
        engine,
        prefix="nplus1",
        expense_count=25,
    )

    query_counts_by_limit: dict[int, int] = {}
    statements_for_limit_20: list[str] = []

    for limit in (1, 5, 20, 25):
        with count_sql_queries(engine) as executed_queries:
            res = client.get(
                f"/api/v1/groups/{group_id}/expenses",
                params={"page": 1, "limit": limit},
                headers=alice["headers"],
            )

        assert res.status_code == 200
        body = res.json()
        assert len(body["items"]) == limit
        assert body["meta"]["page"] == 1
        assert body["meta"]["limit"] == limit
        assert body["meta"]["total_items"] == 25

        # Xác nhận sắp xếp giảm dần theo expense_date và đủ dữ liệu lồng nhau
        dates = [item["expense_date"] for item in body["items"]]
        assert dates == sorted(dates, reverse=True)
        for item in body["items"]:
            assert item["paid_by"]["full_name"] in {"Nguyễn Văn A", "Trần Thị B", "Lê Văn C"}
            assert bool(item["category"]["name"])
            assert len(item["splits"]) == 3
            assert {s["full_name"] for s in item["splits"]} == {
                "Nguyễn Văn A",
                "Trần Thị B",
                "Lê Văn C",
            }
            assert all(s["amount"] == "100000.00" for s in item["splits"])

        query_counts_by_limit[limit] = len(executed_queries)
        if limit == 20:
            statements_for_limit_20 = list(executed_queries)

    # Khẳng định tổng số câu SQL là hằng số cố định = 5, hoàn toàn không tăng theo limit (1 -> 5 -> 20 -> 25)
    assert query_counts_by_limit == {1: 5, 5: 5, 20: 5, 25: 5}

    # Đối chiếu cấu trúc chính xác của 5 câu lệnh SQL khi gọi limit=20
    assert "FROM users" in statements_for_limit_20[0]
    assert "FROM group_members" in statements_for_limit_20[1]
    assert "count(expenses.id)" in statements_for_limit_20[2]
    assert "FROM expenses" in statements_for_limit_20[3]
    assert "LEFT OUTER JOIN users" in statements_for_limit_20[3]
    assert "LEFT OUTER JOIN categories" in statements_for_limit_20[3]
    assert (
        "ORDER BY expenses.expense_date DESC, expenses.created_at DESC, expenses.id DESC"
        in statements_for_limit_20[3]
    )
    assert "FROM expense_splits" in statements_for_limit_20[4]
    assert "LEFT OUTER JOIN users" in statements_for_limit_20[4]
    assert "IN (" in statements_for_limit_20[4]


def test_get_expenses_with_sql_echo_enabled_logs_exact_five_constant_queries(
    migrated_list_test_engine: Engine,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Bật trực tiếp echo=True (SQL_ECHO=True) trên Engine thật và kiểm chứng log SQL phát sinh khi gọi limit=20."""
    _cleanup_test_data(migrated_list_test_engine)
    echo_engine = create_engine(
        settings.TEST_DATABASE_URL,
        echo=True,
        pool_pre_ping=True,
    )
    echo_session_local = sessionmaker(
        bind=echo_engine,
        autocommit=False,
        autoflush=False,
        expire_on_commit=False,
    )

    def override_get_db() -> Generator[Session, None, None]:
        db = echo_session_local()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = override_get_db
    try:
        with TestClient(app) as client:
            group_id, alice, _bob, _charlie, _cat_ids = _seed_group_with_expenses(
                client,
                migrated_list_test_engine,
                prefix="sqlecho",
                expense_count=20,
            )

            caplog.clear()
            with (
                caplog.at_level(logging.INFO, logger="sqlalchemy.engine.Engine"),
                count_sql_queries(echo_engine) as executed_queries,
            ):
                res = client.get(
                    f"/api/v1/groups/{group_id}/expenses",
                    params={"page": 1, "limit": 20},
                    headers=alice["headers"],
                )

            assert res.status_code == 200
            assert len(res.json()["items"]) == 20
            assert len(executed_queries) == 5

            select_logs = [
                record.getMessage()
                for record in caplog.records
                if record.name == "sqlalchemy.engine.Engine"
                and record.getMessage().lstrip().startswith("SELECT ")
            ]
            assert len(select_logs) == 5
    finally:
        app.dependency_overrides.clear()
        echo_engine.dispose()
        _cleanup_test_data(migrated_list_test_engine)


# ============================================================================
# BỘ TEST E2-T3: PHÂN TRANG, LỌC, SẮP XẾP, PHÂN QUYỀN, SAI BIÊN & N+1
# ----------------------------------------------------------------------------
# Dữ liệu seed cố định (idx = 0..24):
#   - paid_by      : idx % 3 -> 0 = alice, 1 = bob, 2 = charlie
#   - category_id  : category_ids[idx % 5]
#   - expense_date : SEED_BASE_TIME + idx giờ (UTC)
#   - title        : "Khoản chi #{idx + 1:02d}"
# ============================================================================


def _iso_utc(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _seed_time(idx: int) -> datetime:
    return SEED_BASE_TIME + timedelta(hours=idx)


def _title(idx: int) -> str:
    return f"Khoản chi #{idx + 1:02d}"


def _expected_titles_desc(indexes: list[int]) -> list[str]:
    """Danh sách tiêu đề kỳ vọng theo thứ tự expense_date giảm dần."""
    return [_title(i) for i in sorted(indexes, reverse=True)]


def _list_expenses(
    client: TestClient,
    group_id: str,
    headers: dict[str, str],
    **params: Any,
) -> Any:
    return client.get(
        f"/api/v1/groups/{group_id}/expenses",
        params=params,
        headers=headers,
    )


def _assert_error_envelope(
    response: Any,
    *,
    expected_status: int,
    expected_code: str,
) -> dict[str, Any]:
    assert response.status_code == expected_status, response.text
    body = response.json()
    assert set(body.keys()) == {"error"}
    assert set(body["error"].keys()) == {"code", "message", "details"}
    assert body["error"]["code"] == expected_code
    return body["error"]


# ----------------------------------------------------------------------------
# 1. PHÂN TRANG: trang đầu, trang giữa, trang cuối, trang rỗng
# ----------------------------------------------------------------------------


def test_pagination_first_middle_last_and_empty_pages(
    expense_list_test_env: tuple[TestClient, Engine],
) -> None:
    client, engine = expense_list_test_env
    group_id, alice, *_ = _seed_group_with_expenses(client, engine, prefix="page")
    all_indexes = list(range(SEED_EXPENSE_COUNT))

    # Trang đầu (page=1, limit=10) -> 10 khoản chi mới nhất (#25 -> #16)
    res_first = _list_expenses(client, group_id, alice["headers"], page=1, limit=10)
    assert res_first.status_code == 200
    first = res_first.json()
    assert first["meta"] == {"page": 1, "limit": 10, "total_items": 25, "total_pages": 3}
    assert [i["title"] for i in first["items"]] == _expected_titles_desc(all_indexes[15:25])

    # Trang giữa (page=2) -> #15 -> #06
    res_middle = _list_expenses(client, group_id, alice["headers"], page=2, limit=10)
    middle = res_middle.json()
    assert middle["meta"] == {"page": 2, "limit": 10, "total_items": 25, "total_pages": 3}
    assert [i["title"] for i in middle["items"]] == _expected_titles_desc(all_indexes[5:15])

    # Trang cuối (page=3) -> chỉ còn 5 khoản chi cũ nhất (#05 -> #01)
    res_last = _list_expenses(client, group_id, alice["headers"], page=3, limit=10)
    last = res_last.json()
    assert last["meta"] == {"page": 3, "limit": 10, "total_items": 25, "total_pages": 3}
    assert [i["title"] for i in last["items"]] == _expected_titles_desc(all_indexes[0:5])

    # Trang rỗng (page=4 vượt total_pages) -> 200 OK, items rỗng, meta giữ đúng tổng
    res_empty = _list_expenses(client, group_id, alice["headers"], page=4, limit=10)
    assert res_empty.status_code == 200
    assert res_empty.json() == {
        "items": [],
        "meta": {"page": 4, "limit": 10, "total_items": 25, "total_pages": 3},
    }

    # Ghép 3 trang: không trùng lặp, không bỏ sót bản ghi nào
    collected_ids = [i["id"] for page in (first, middle, last) for i in page["items"]]
    assert len(collected_ids) == 25
    assert len(set(collected_ids)) == 25

    # Giá trị mặc định: không truyền page/limit -> page=1, limit=20
    res_default = _list_expenses(client, group_id, alice["headers"])
    default_body = res_default.json()
    assert default_body["meta"] == {"page": 1, "limit": 20, "total_items": 25, "total_pages": 2}
    assert len(default_body["items"]) == 20

    # Biên trên hợp lệ: limit=100 -> trả toàn bộ 25 bản ghi trong 1 trang
    res_max = _list_expenses(client, group_id, alice["headers"], limit=100)
    assert res_max.status_code == 200
    assert res_max.json()["meta"] == {"page": 1, "limit": 100, "total_items": 25, "total_pages": 1}
    assert len(res_max.json()["items"]) == 25


def test_pagination_on_group_without_expenses_returns_zero_pages(
    expense_list_test_env: tuple[TestClient, Engine],
) -> None:
    client, _engine = expense_list_test_env
    owner = _register_and_login(client, prefix="emptygrp.owner", full_name="Chủ Nhóm Rỗng")
    grp_res = client.post(
        "/api/v1/groups",
        json={"name": "Nhóm chưa có khoản chi", "currency": "VND"},
        headers=owner["headers"],
    )
    assert grp_res.status_code == 201

    res = _list_expenses(client, grp_res.json()["id"], owner["headers"])
    assert res.status_code == 200
    assert res.json() == {
        "items": [],
        "meta": {"page": 1, "limit": 20, "total_items": 0, "total_pages": 0},
    }


# ----------------------------------------------------------------------------
# 2. THỨ TỰ SẮP XẾP: expense_date giảm dần (kể cả khoản chi nhập bù tháng trước)
# ----------------------------------------------------------------------------


def test_sorting_by_expense_date_desc_including_backdated_and_timezone_input(
    expense_list_test_env: tuple[TestClient, Engine],
) -> None:
    client, engine = expense_list_test_env
    group_id, alice, bob, _charlie, cat_ids = _seed_group_with_expenses(
        client, engine, prefix="sort"
    )

    # Tạo thêm qua API: 1 khoản chi nhập bù tháng trước (phải nằm cuối danh sách)
    # và 1 khoản chi nhập giờ +07:00 nhưng là thời điểm mới nhất theo UTC (phải nằm đầu).
    backdated = client.post(
        f"/api/v1/groups/{group_id}/expenses",
        headers=bob["headers"],
        json={
            "title": "Hóa đơn nhập bù tháng 10",
            "total_amount": "90000.00",
            "paid_by_user_id": bob["id"],
            "category_id": cat_ids[0],
            "expense_date": "2026-10-15T08:00:00Z",
            "split_type": "EQUAL",
            "splits": [{"user_id": alice["id"]}, {"user_id": bob["id"]}],
        },
    )
    assert backdated.status_code == 201

    newest = client.post(
        f"/api/v1/groups/{group_id}/expenses",
        headers=alice["headers"],
        json={
            "title": "Khoản chi mới nhất (+07:00)",
            "total_amount": "50000.00",
            "paid_by_user_id": alice["id"],
            "category_id": cat_ids[1],
            # 2026-11-03T09:00:00+07:00 == 2026-11-03T02:00:00Z (sau mọi bản ghi seed)
            "expense_date": "2026-11-03T09:00:00+07:00",
            "split_type": "EQUAL",
            "splits": [{"user_id": alice["id"]}],
        },
    )
    assert newest.status_code == 201

    res = _list_expenses(client, group_id, alice["headers"], limit=100)
    assert res.status_code == 200
    items = res.json()["items"]
    assert len(items) == 27

    dates = [datetime.fromisoformat(i["expense_date"].replace("Z", "+00:00")) for i in items]
    assert dates == sorted(dates, reverse=True)
    assert all(earlier > later for earlier, later in zip(dates, dates[1:]))

    assert items[0]["title"] == "Khoản chi mới nhất (+07:00)"
    assert items[0]["expense_date"] == "2026-11-03T02:00:00Z"
    assert items[-1]["title"] == "Hóa đơn nhập bù tháng 10"
    assert items[-1]["expense_date"] == "2026-10-15T08:00:00Z"
    assert [i["title"] for i in items[1:-1]] == _expected_titles_desc(list(range(25)))

    # Mọi phần tử đều giữ đúng cấu trúc chi tiết khoản chi từ E2-T2
    for item in items:
        assert set(item.keys()) == {
            "id",
            "group_id",
            "title",
            "total_amount",
            "split_type",
            "paid_by",
            "category",
            "splits",
            "expense_date",
        }
        assert item["group_id"] == group_id
        assert item["expense_date"].endswith("Z")


# ----------------------------------------------------------------------------
# 3. LỌC ĐƠN LẺ: user_id, category_id, from_date, to_date
# ----------------------------------------------------------------------------


def test_single_filters_user_category_from_date_and_to_date(
    expense_list_test_env: tuple[TestClient, Engine],
) -> None:
    client, engine = expense_list_test_env
    group_id, alice, bob, charlie, cat_ids = _seed_group_with_expenses(
        client, engine, prefix="single"
    )
    headers = alice["headers"]

    # 3.1 Lọc theo user_id (người trả tiền = bob -> idx % 3 == 1)
    bob_indexes = [i for i in range(25) if i % 3 == 1]
    res_user = _list_expenses(client, group_id, headers, user_id=bob["id"], limit=100)
    assert res_user.status_code == 200
    body_user = res_user.json()
    assert body_user["meta"]["total_items"] == len(bob_indexes) == 8
    assert [i["title"] for i in body_user["items"]] == _expected_titles_desc(bob_indexes)
    assert all(i["paid_by"] == {"id": bob["id"], "full_name": "Trần Thị B"} for i in body_user["items"])
    # user_id chỉ lọc theo NGƯỜI TRẢ TIỀN, không lọc theo người tham gia chia tiền
    assert all(len(i["splits"]) == 3 for i in body_user["items"])

    # 3.2 Lọc theo category_id (category_ids[0] -> idx % 5 == 0)
    cat_indexes = [i for i in range(25) if i % 5 == 0]
    res_cat = _list_expenses(client, group_id, headers, category_id=cat_ids[0], limit=100)
    body_cat = res_cat.json()
    assert body_cat["meta"]["total_items"] == len(cat_indexes) == 5
    assert [i["title"] for i in body_cat["items"]] == _expected_titles_desc(cat_indexes)
    assert all(i["category"]["id"] == cat_ids[0] for i in body_cat["items"])

    # 3.3 Lọc theo from_date (bao gồm mốc biên >=) -> idx 20..24
    res_from = _list_expenses(
        client, group_id, headers, from_date=_iso_utc(_seed_time(20)), limit=100
    )
    body_from = res_from.json()
    assert body_from["meta"]["total_items"] == 5
    assert [i["title"] for i in body_from["items"]] == _expected_titles_desc(list(range(20, 25)))

    # 3.4 Lọc theo to_date (bao gồm mốc biên <=) -> idx 0..4
    res_to = _list_expenses(
        client, group_id, headers, to_date=_iso_utc(_seed_time(4)), limit=100
    )
    body_to = res_to.json()
    assert body_to["meta"]["total_items"] == 5
    assert [i["title"] for i in body_to["items"]] == _expected_titles_desc(list(range(0, 5)))

    # 3.5 from_date truyền múi giờ +07:00 phải được quy đổi đúng về UTC
    #     _seed_time(20) = 2026-11-02T06:00:00Z == 2026-11-02T13:00:00+07:00
    res_from_vn = _list_expenses(
        client, group_id, headers, from_date="2026-11-02T13:00:00+07:00", limit=100
    )
    assert res_from_vn.status_code == 200
    assert res_from_vn.json()["meta"]["total_items"] == 5

    # 3.6 Lọc theo người trả tiền không có khoản chi nào -> 200 OK, danh sách rỗng
    res_none = _list_expenses(client, group_id, headers, user_id=str(uuid.uuid4()))
    assert res_none.status_code == 200
    assert res_none.json() == {
        "items": [],
        "meta": {"page": 1, "limit": 20, "total_items": 0, "total_pages": 0},
    }

    # Kiểm chứng charlie cũng lọc đúng (idx % 3 == 2)
    res_charlie = _list_expenses(client, group_id, headers, user_id=charlie["id"], limit=100)
    assert res_charlie.json()["meta"]["total_items"] == len([i for i in range(25) if i % 3 == 2])


# ----------------------------------------------------------------------------
# 4. LỌC KẾT HỢP NHIỀU ĐIỀU KIỆN (+ phân trang trên tập đã lọc)
# ----------------------------------------------------------------------------


def test_combined_filters_with_pagination(
    expense_list_test_env: tuple[TestClient, Engine],
) -> None:
    client, engine = expense_list_test_env
    group_id, alice, _bob, charlie, cat_ids = _seed_group_with_expenses(
        client, engine, prefix="combo"
    )
    headers = alice["headers"]

    # 4.1 user_id (alice) + category_id (cat_ids[0]) -> idx % 15 == 0 -> {0, 15}
    res_user_cat = _list_expenses(
        client, group_id, headers, user_id=alice["id"], category_id=cat_ids[0]
    )
    body_user_cat = res_user_cat.json()
    assert body_user_cat["meta"]["total_items"] == 2
    assert [i["title"] for i in body_user_cat["items"]] == _expected_titles_desc([0, 15])

    # 4.2 Kết hợp đủ 4 điều kiện: alice + cat_ids[0] + [idx 10 .. idx 24] -> {15}
    res_all_4 = _list_expenses(
        client,
        group_id,
        headers,
        user_id=alice["id"],
        category_id=cat_ids[0],
        from_date=_iso_utc(_seed_time(10)),
        to_date=_iso_utc(_seed_time(24)),
    )
    body_all_4 = res_all_4.json()
    assert body_all_4["meta"] == {"page": 1, "limit": 20, "total_items": 1, "total_pages": 1}
    assert [i["title"] for i in body_all_4["items"]] == [_title(15)]
    only = body_all_4["items"][0]
    assert only["paid_by"]["id"] == alice["id"]
    assert only["category"]["id"] == cat_ids[0]

    # 4.3 Khoảng thời gian [idx 5 .. idx 14] + category_ids[2] -> idx % 5 == 2 -> {7, 12}
    res_range_cat = _list_expenses(
        client,
        group_id,
        headers,
        category_id=cat_ids[2],
        from_date=_iso_utc(_seed_time(5)),
        to_date=_iso_utc(_seed_time(14)),
    )
    assert [i["title"] for i in res_range_cat.json()["items"]] == _expected_titles_desc([7, 12])

    # 4.4 from_date == to_date (khoảng thời gian 1 điểm) -> đúng 1 bản ghi idx 9
    exact_moment = _iso_utc(_seed_time(9))
    res_point = _list_expenses(
        client, group_id, headers, from_date=exact_moment, to_date=exact_moment
    )
    assert res_point.status_code == 200
    assert [i["title"] for i in res_point.json()["items"]] == [_title(9)]

    # 4.5 Lọc kết hợp + phân trang: alice có 9 khoản chi (idx 0,3,...,24), limit=4 -> 3 trang
    alice_indexes = [i for i in range(25) if i % 3 == 0]
    expected_alice_titles = _expected_titles_desc(alice_indexes)
    collected: list[str] = []
    for page in (1, 2, 3):
        res_page = _list_expenses(
            client, group_id, headers, user_id=alice["id"], page=page, limit=4
        )
        body_page = res_page.json()
        assert body_page["meta"] == {
            "page": page,
            "limit": 4,
            "total_items": 9,
            "total_pages": 3,
        }
        collected.extend(i["title"] for i in body_page["items"])
    assert collected == expected_alice_titles
    res_page_4 = _list_expenses(client, group_id, headers, user_id=alice["id"], page=4, limit=4)
    assert res_page_4.json()["items"] == []

    # 4.6 Tổ hợp không có kết quả: charlie (idx%3==2) + cat_ids[0] (idx%5==0) + idx <= 4 -> rỗng
    res_no_match = _list_expenses(
        client,
        group_id,
        headers,
        user_id=charlie["id"],
        category_id=cat_ids[0],
        to_date=_iso_utc(_seed_time(4)),
    )
    assert res_no_match.status_code == 200
    assert res_no_match.json()["meta"] == {
        "page": 1,
        "limit": 20,
        "total_items": 0,
        "total_pages": 0,
    }


# ----------------------------------------------------------------------------
# 5. PHÂN QUYỀN: 401 thiếu token, 403 user ngoài nhóm, 404 nhóm không tồn tại,
#    cô lập dữ liệu giữa các nhóm (không rò rỉ khoản chi của nhóm khác)
# ----------------------------------------------------------------------------


def test_authorization_401_403_404_and_group_data_isolation(
    expense_list_test_env: tuple[TestClient, Engine],
) -> None:
    client, engine = expense_list_test_env
    group_id, alice, bob, _charlie, cat_ids = _seed_group_with_expenses(
        client, engine, prefix="authz"
    )
    outsider = _register_and_login(client, prefix="authz.outsider", full_name="Người Ngoài Nhóm")

    # 401: không gửi Bearer token
    res_401 = client.get(f"/api/v1/groups/{group_id}/expenses")
    _assert_error_envelope(res_401, expected_status=401, expected_code="UNAUTHORIZED")

    # 403: user đã đăng nhập nhưng không thuộc nhóm (kể cả khi kèm bộ lọc hợp lệ)
    res_403 = _list_expenses(client, group_id, outsider["headers"])
    _assert_error_envelope(res_403, expected_status=403, expected_code="GROUP_ACCESS_DENIED")
    res_403_filtered = _list_expenses(
        client, group_id, outsider["headers"], user_id=alice["id"], page=1, limit=5
    )
    _assert_error_envelope(
        res_403_filtered, expected_status=403, expected_code="GROUP_ACCESS_DENIED"
    )
    # Không lộ bất kỳ dữ liệu khoản chi nào trong phản hồi 403
    assert "Khoản chi #" not in res_403.text

    # 404: nhóm không tồn tại
    res_404 = _list_expenses(client, str(uuid.uuid4()), alice["headers"])
    _assert_error_envelope(res_404, expected_status=404, expected_code="GROUP_NOT_FOUND")

    # Cô lập dữ liệu: bob tạo nhóm riêng (không có alice) và ghi 1 khoản chi
    other_grp = client.post(
        "/api/v1/groups",
        json={"name": "Nhóm riêng của Bob", "currency": "VND"},
        headers=bob["headers"],
    )
    assert other_grp.status_code == 201
    other_group_id = other_grp.json()["id"]
    other_exp = client.post(
        f"/api/v1/groups/{other_group_id}/expenses",
        headers=bob["headers"],
        json={
            "title": "Khoản chi bí mật nhóm khác",
            "total_amount": "10000.00",
            "paid_by_user_id": bob["id"],
            "category_id": cat_ids[0],
            "expense_date": "2026-11-05T10:00:00Z",
            "split_type": "EQUAL",
            "splits": [{"user_id": bob["id"]}],
        },
    )
    assert other_exp.status_code == 201

    # alice không thuộc nhóm của bob -> 403
    res_alice_other = _list_expenses(client, other_group_id, alice["headers"])
    _assert_error_envelope(
        res_alice_other, expected_status=403, expected_code="GROUP_ACCESS_DENIED"
    )

    # Danh sách nhóm gốc vẫn đúng 25 khoản chi, không chứa khoản chi của nhóm khác
    # (kể cả khi lọc theo user_id = bob)
    res_main = _list_expenses(client, group_id, alice["headers"], user_id=bob["id"], limit=100)
    titles = [i["title"] for i in res_main.json()["items"]]
    assert "Khoản chi bí mật nhóm khác" not in titles
    assert res_main.json()["meta"]["total_items"] == 8

    # bob xem nhóm riêng chỉ thấy đúng 1 khoản chi của nhóm đó
    res_bob_other = _list_expenses(client, other_group_id, bob["headers"])
    assert res_bob_other.json()["meta"]["total_items"] == 1
    assert res_bob_other.json()["items"][0]["title"] == "Khoản chi bí mật nhóm khác"


# ----------------------------------------------------------------------------
# 6. THAM SỐ SAI BIÊN: limit > 100, limit < 1, page < 1, sai định dạng -> 422;
#    from_date > to_date -> 400 INVALID_DATE_RANGE
# ----------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("params", "expected_field"),
    [
        ({"limit": 101}, "query.limit"),
        ({"limit": 1000}, "query.limit"),
        ({"limit": 0}, "query.limit"),
        ({"limit": -5}, "query.limit"),
        ({"page": 0}, "query.page"),
        ({"page": -1}, "query.page"),
        ({"page": "abc"}, "query.page"),
        ({"category_id": 0}, "query.category_id"),
        ({"user_id": "not-a-uuid"}, "query.user_id"),
        ({"from_date": "18/11/2026"}, "query.from_date"),
        ({"to_date": "khong-phai-ngay"}, "query.to_date"),
    ],
)
def test_invalid_query_parameter_bounds_return_422(
    expense_list_test_env: tuple[TestClient, Engine],
    params: dict[str, Any],
    expected_field: str,
) -> None:
    client, _engine = expense_list_test_env
    owner = _register_and_login(client, prefix="bounds.owner", full_name="Kiểm Tra Biên")
    grp_res = client.post(
        "/api/v1/groups",
        json={"name": "Nhóm kiểm tra biên", "currency": "VND"},
        headers=owner["headers"],
    )
    assert grp_res.status_code == 201

    res = _list_expenses(client, grp_res.json()["id"], owner["headers"], **params)
    error = _assert_error_envelope(res, expected_status=422, expected_code="VALIDATION_ERROR")
    assert any(detail["field"] == expected_field for detail in error["details"])


def test_from_date_greater_than_to_date_returns_400(
    expense_list_test_env: tuple[TestClient, Engine],
) -> None:
    client, engine = expense_list_test_env
    group_id, alice, *_ = _seed_group_with_expenses(client, engine, prefix="range")

    # Cùng múi giờ UTC
    res_utc = _list_expenses(
        client,
        group_id,
        alice["headers"],
        from_date="2026-11-30T00:00:00Z",
        to_date="2026-11-01T00:00:00Z",
    )
    error_utc = _assert_error_envelope(
        res_utc, expected_status=400, expected_code="INVALID_DATE_RANGE"
    )
    assert error_utc["details"] == {
        "from_date": "2026-11-30T00:00:00Z",
        "to_date": "2026-11-01T00:00:00Z",
    }

    # Khác múi giờ: chuỗi to_date "nhìn" lớn hơn nhưng sau khi quy đổi UTC lại nhỏ hơn
    # from = 2026-11-18T10:00:00Z, to = 2026-11-18T15:00:00+07:00 == 2026-11-18T08:00:00Z
    res_tz = _list_expenses(
        client,
        group_id,
        alice["headers"],
        from_date="2026-11-18T10:00:00Z",
        to_date="2026-11-18T15:00:00+07:00",
    )
    error_tz = _assert_error_envelope(
        res_tz, expected_status=400, expected_code="INVALID_DATE_RANGE"
    )
    assert error_tz["details"]["to_date"] == "2026-11-18T08:00:00Z"

    # User ngoài nhóm gửi khoảng thời gian sai vẫn nhận 403 (phân quyền được kiểm tra trước)
    outsider = _register_and_login(client, prefix="range.outsider", full_name="Người Ngoài")
    res_outsider = _list_expenses(
        client,
        group_id,
        outsider["headers"],
        from_date="2026-11-30T00:00:00Z",
        to_date="2026-11-01T00:00:00Z",
    )
    _assert_error_envelope(res_outsider, expected_status=403, expected_code="GROUP_ACCESS_DENIED")


# ----------------------------------------------------------------------------
# 7. KHẲNG ĐỊNH KHÔNG N+1 KHI KẾT HỢP BỘ LỌC & PHÂN TRANG
# ----------------------------------------------------------------------------


def test_no_n_plus_1_with_filters_pagination_and_empty_short_circuit(
    expense_list_test_env: tuple[TestClient, Engine],
) -> None:
    client, engine = expense_list_test_env
    group_id, alice, bob, _charlie, cat_ids = _seed_group_with_expenses(
        client, engine, prefix="nplus1f", expense_count=25
    )

    scenarios: list[tuple[dict[str, Any], int]] = [
        ({"page": 1, "limit": 20}, 20),
        ({"page": 2, "limit": 20}, 5),
        ({"user_id": bob["id"], "limit": 100}, 8),
        ({"category_id": cat_ids[1], "from_date": _iso_utc(_seed_time(0))}, 5),
        (
            {
                "user_id": alice["id"],
                "from_date": _iso_utc(_seed_time(3)),
                "to_date": _iso_utc(_seed_time(21)),
                "page": 2,
                "limit": 3,
            },
            3,
        ),
    ]

    for params, expected_items in scenarios:
        with count_sql_queries(engine) as executed:
            res = _list_expenses(client, group_id, alice["headers"], **params)
        assert res.status_code == 200, res.text
        body = res.json()
        assert len(body["items"]) == expected_items, params
        # Mọi object lồng nhau đều được nạp sẵn (không lazy-load sau khi trả về)
        for item in body["items"]:
            assert item["paid_by"]["full_name"]
            assert item["category"]["name"]
            assert len(item["splits"]) == 3
            assert all(s["full_name"] for s in item["splits"])
        # Luôn đúng 5 câu SQL: user + membership + COUNT + expenses(JOIN N:1) + splits(IN + JOIN user)
        assert len(executed) == 5, (params, executed)
        select_splits = [s for s in executed if "FROM expense_splits" in s]
        assert len(select_splits) == 1
        assert not any(
            "FROM categories" in s and "FROM expenses" not in s for s in executed
        ), "Phát sinh truy vấn categories riêng lẻ (dấu hiệu N+1)"

    # Trang rỗng / không có kết quả: short-circuit, bỏ qua hoàn toàn 2 câu tải dữ liệu -> 3 câu
    for empty_params in (
        {"page": 99, "limit": 20},
        {"user_id": str(uuid.uuid4())},
    ):
        with count_sql_queries(engine) as executed_empty:
            res_empty = _list_expenses(client, group_id, alice["headers"], **empty_params)
        assert res_empty.status_code == 200
        assert res_empty.json()["items"] == []
        assert len(executed_empty) == 3, (empty_params, executed_empty)
        assert not any("FROM expense_splits" in s for s in executed_empty)

    # Lỗi phân quyền / sai khoảng thời gian: dừng sớm, không truy vấn bảng expenses
    outsider = _register_and_login(client, prefix="nplus1f.outsider", full_name="Người Ngoài")
    with count_sql_queries(engine) as executed_403:
        res_403 = _list_expenses(client, group_id, outsider["headers"])
    assert res_403.status_code == 403
    assert not any("FROM expenses" in s for s in executed_403)

    with count_sql_queries(engine) as executed_400:
        res_400 = _list_expenses(
            client,
            group_id,
            alice["headers"],
            from_date="2026-11-30T00:00:00Z",
            to_date="2026-11-01T00:00:00Z",
        )
    assert res_400.status_code == 400
    assert not any("FROM expenses" in s for s in executed_400)


def test_sorting_tiebreaker_created_at_desc_and_id_desc_prevents_page_drift(
    expense_list_test_env: tuple[TestClient, Engine],
) -> None:
    """Khi nhiều khoản chi trùng mốc expense_date (và thậm chí trùng created_at),
    thứ tự phụ created_at DESC, id DESC đảm bảo phân trang ổn định, không nhảy hay trùng dòng.
    """
    client, engine = expense_list_test_env
    alice = _register_and_login(client, prefix="tie.alice", full_name="Nguyễn Văn A")
    grp_res = client.post(
        "/api/v1/groups",
        json={"name": "Nhóm kiểm chứng tie-breaker", "currency": "VND"},
        headers=alice["headers"],
    )
    assert grp_res.status_code == 201
    group_id = uuid.UUID(grp_res.json()["id"])

    same_expense_date = datetime(2026, 11, 18, 12, 0, 0, tzinfo=timezone.utc)
    t_older = datetime(2026, 11, 18, 12, 0, 1, tzinfo=timezone.utc)
    t_newer = datetime(2026, 11, 18, 12, 0, 5, tzinfo=timezone.utc)

    # 4 UUID cố định để kiểm chứng thứ tự id DESC khi cùng expense_date & cùng created_at
    id_low = uuid.UUID("00000000-0000-4000-8000-000000000001")
    id_mid = uuid.UUID("00000000-0000-4000-8000-000000000002")
    id_high = uuid.UUID("00000000-0000-4000-8000-000000000003")
    id_newest = uuid.UUID("00000000-0000-4000-8000-000000000004")

    with Session(engine) as session:
        cat_id = session.scalar(select(Category.id).order_by(Category.id.asc()))
        assert cat_id is not None

        specs = [
            (id_low, "Cùng giờ - created_at cũ - id nhỏ", t_older),
            (id_high, "Cùng giờ - created_at cũ - id lớn", t_older),
            (id_mid, "Cùng giờ - created_at mới - id giữa", t_newer),
            (id_newest, "Cùng giờ - created_at mới - id lớn nhất", t_newer),
        ]
        for exp_id, title, created_at in specs:
            session.add(
                Expense(
                    id=exp_id,
                    group_id=group_id,
                    paid_by_user_id=uuid.UUID(alice["id"]),
                    created_by_user_id=uuid.UUID(alice["id"]),
                    category_id=cat_id,
                    title=title,
                    total_amount=Decimal("50000.00"),
                    split_type="EQUAL",
                    expense_date=same_expense_date,
                    created_at=created_at,
                    updated_at=created_at,
                )
            )
            session.flush()
            session.add(
                ExpenseSplit(
                    id=uuid.uuid4(),
                    expense_id=exp_id,
                    user_id=uuid.UUID(alice["id"]),
                    amount=Decimal("50000.00"),
                    percentage=None,
                )
            )
        session.commit()

    # Thứ tự kỳ vọng chặt chẽ theo (expense_date DESC, created_at DESC, id DESC)
    expected_ids = [str(id_newest), str(id_mid), str(id_high), str(id_low)]

    # Phân trang limit=2 (trang 1 và trang 2) -> không nhảy dòng, không trùng lặp
    page_1 = _list_expenses(client, str(group_id), alice["headers"], page=1, limit=2)
    page_2 = _list_expenses(client, str(group_id), alice["headers"], page=2, limit=2)
    assert page_1.status_code == 200
    assert page_2.status_code == 200

    p1_ids = [item["id"] for item in page_1.json()["items"]]
    p2_ids = [item["id"] for item in page_2.json()["items"]]
    assert p1_ids == expected_ids[:2]
    assert p2_ids == expected_ids[2:]
    assert p1_ids + p2_ids == expected_ids
