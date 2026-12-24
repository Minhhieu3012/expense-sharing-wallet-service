from decimal import Decimal
from unittest.mock import MagicMock
from uuid import uuid4

import pytest
from sqlalchemy.orm import Session

from app.core.exceptions import BadRequestException, NotFoundException
from app.models import User, Wallet
from app.schemas.settlement import SettlementRequest
from app.schemas.wallet import WalletTopUpRequest
from app.services.settlement_service import settle_group_debt
from app.services.wallet_service import (
    MAX_WALLET_BALANCE,
    get_personal_wallet,
    list_wallet_ledger,
    top_up_wallet,
)


def test_missing_personal_wallet():
    db = MagicMock(spec=Session)
    db.scalar.return_value = None
    with pytest.raises(NotFoundException) as error:
        get_personal_wallet(db, uuid4())
    assert error.value.code == "WALLET_NOT_FOUND"


def test_top_up_exceeding_wallet_capacity_rolls_back_before_ledger_insert():
    db = MagicMock(spec=Session)
    wallet = Wallet(user_id=uuid4(), balance=MAX_WALLET_BALANCE)
    db.scalar.return_value = wallet
    with pytest.raises(BadRequestException) as error:
        top_up_wallet(db, wallet.user_id, WalletTopUpRequest(amount="0.01"))
    assert error.value.code == "WALLET_BALANCE_LIMIT_EXCEEDED"
    assert wallet.balance == MAX_WALLET_BALANCE
    db.add.assert_not_called()
    db.rollback.assert_called_once()


@pytest.mark.parametrize(("params", "code"), [
    ({"page": 0}, "INVALID_PAGINATION"),
    ({"transaction_type": "UNKNOWN"}, "INVALID_TRANSACTION_TYPE"),
])
def test_invalid_ledger_filters_stop_before_count_query(params, code):
    db = MagicMock(spec=Session)
    db.scalar.return_value = Wallet(id=uuid4())
    with pytest.raises(BadRequestException) as error:
        list_wallet_ledger(db, uuid4(), **params)
    assert error.value.code == code
    db.scalar.assert_called_once()
    db.scalars.assert_not_called()


def test_settlement_rolls_back_when_payee_wallet_is_missing():
    db = MagicMock(spec=Session)
    payer = User(id=uuid4())
    wallet = Wallet(user_id=payer.id, balance=Decimal("10.00"))
    db.scalars.return_value = [wallet]
    payload = SettlementRequest(payee_id=uuid4(), amount="5.00")
    with pytest.raises(NotFoundException) as error:
        settle_group_debt(db, uuid4(), current_user=payer, payload=payload)
    assert error.value.code == "WALLET_NOT_FOUND"
    assert wallet.balance == Decimal("10.00")
    db.add.assert_not_called()
    db.rollback.assert_called_once()
