import os
import socket
import subprocess
import sys
import threading
import time
from uuid import uuid4

import httpx
import pytest
import uvicorn
from sqlalchemy import create_engine, delete, select
from sqlalchemy.orm import sessionmaker

from app.core.config import settings
from app.core.database import get_db
from app.core.redis import redis_client
from app.main import app
from app.models import Expense, Group, LedgerTransaction, Settlement, User, Wallet


@pytest.fixture
def account_domain():
    return f"{uuid4().hex}.example.com"


@pytest.fixture
def test_engine():
    subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        env={**os.environ, "ALEMBIC_DATABASE_URL": settings.TEST_DATABASE_URL},
        check=True,
    )
    assert redis_client.ping()
    engine = create_engine(settings.TEST_DATABASE_URL)
    try:
        yield engine
    finally:
        engine.dispose()


@pytest.fixture
def api(account_domain, test_engine):
    """Route requests to the migrated PostgreSQL test database over real HTTP."""
    engine = test_engine
    sessions = sessionmaker(engine, autoflush=False, expire_on_commit=False)

    def test_db():
        with sessions() as db:
            yield db

    app.dependency_overrides[get_db] = test_db
    server = uvicorn.Server(uvicorn.Config(app, log_config=None, access_log=False, ws="none"))
    try:
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            port = listener.getsockname()[1]
            worker = threading.Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
            worker.start()
            try:
                deadline = time.monotonic() + 10
                while not server.started:
                    if not worker.is_alive() or time.monotonic() >= deadline:
                        pytest.fail("Uvicorn failed to start")
                    time.sleep(0.01)
                with httpx.Client(base_url=f"http://127.0.0.1:{port}/api/v1/", trust_env=False) as client:
                    yield client
            finally:
                server.should_exit = True
                worker.join(timeout=10)
    finally:
        app.dependency_overrides.pop(get_db)
        with engine.begin() as db:
            users = select(User.id).where(User.email.endswith(f"@{account_domain}"))
            groups = list(db.scalars(select(Group.id).where(Group.created_by.in_(users))))
            wallets = select(Wallet.id).where(Wallet.user_id.in_(users))
            db.execute(delete(LedgerTransaction).where(LedgerTransaction.wallet_id.in_(wallets)))
            db.execute(delete(Settlement).where(Settlement.group_id.in_(groups)))
            db.execute(delete(Expense).where(Expense.group_id.in_(groups)))
            db.execute(delete(Group).where(Group.id.in_(groups)))
            db.execute(delete(Wallet).where(Wallet.user_id.in_(users)))
            db.execute(delete(User).where(User.id.in_(users)))
        for group_id in groups:
            redis_client.delete(f"analytics:group:{group_id}:monthly:2026:12")
