from datetime import datetime, timedelta, timezone
from decimal import Decimal
from unittest.mock import MagicMock, patch
from uuid import UUID

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from app.core.exceptions import BadRequestException, ForbiddenException, NotFoundException
from app.main import app
from app.models.group import GroupMember
from app.models.user import User

GROUP_ID, PAYER_ID, PAYEE_ID = (UUID(int=index) for index in range(1, 4))


def test_settlement_endpoint_requires_bearer_token() -> None:
    response = TestClient(app).post(
        f"/api/v1/groups/{GROUP_ID}/settle",
        json={"payee_id": str(PAYEE_ID), "amount": "1.00"},
    )
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "UNAUTHORIZED"


@pytest.mark.parametrize("amount", ["0.00", "-0.01", "1.001", "1.230", "NaN", "10000000000000.00", 1.2])
def test_settlement_request_rejects_invalid_amount(amount: object) -> None:
    from app.schemas.settlement import SettlementRequest

    with pytest.raises(ValidationError):
        SettlementRequest.model_validate({"payee_id": PAYEE_ID, "amount": amount})


@pytest.mark.parametrize("extra", ["payer_id", "payer_user_id", "group_id"])
def test_settlement_request_forbids_extra_fields(extra: str) -> None:
    from app.schemas.settlement import SettlementRequest

    with pytest.raises(ValidationError) as error:
        SettlementRequest.model_validate({"payee_id": PAYEE_ID, "amount": "1.20", extra: PAYER_ID})
    assert error.value.errors()[0]["type"] == "extra_forbidden"


def test_settlement_schemas_keep_decimals_and_serialize_money_and_time() -> None:
    from app.schemas.settlement import SettlementRequest, SettlementResponse

    request = SettlementRequest.model_validate_json(
        f'{{"payee_id":"{PAYEE_ID}","amount":"1.2"}}'
    )
    assert isinstance(request.amount, Decimal)
    assert request.amount == Decimal("1.20")
    assert request.note is None
    with pytest.raises(ValidationError):
        SettlementRequest(payee_id=PAYEE_ID, amount=Decimal("1.20"), note="x" * 256)
    response = SettlementResponse(
        settlement_id=UUID(int=4), group_id=GROUP_ID, payer_user_id=PAYER_ID,
        payee_user_id=PAYEE_ID, amount=request.amount, sender_new_balance=Decimal("9"),
        settled_at=datetime(2026, 12, 16, 7, tzinfo=timezone(timedelta(hours=7))),
    )
    assert response.model_dump(mode="json") == {
        "settlement_id": str(UUID(int=4)),
        "group_id": str(GROUP_ID),
        "payer_user_id": str(PAYER_ID),
        "payee_user_id": str(PAYEE_ID),
        "amount": "1.20",
        "sender_new_balance": "9.00",
        "settled_at": "2026-12-16T00:00:00Z",
    }


@pytest.mark.parametrize(
    ("scenario", "exception_type", "status_code", "error_code"),
    [
        ("outsider", ForbiddenException, 403, "GROUP_ACCESS_DENIED"),
        ("missing_group", NotFoundException, 404, "GROUP_NOT_FOUND"),
        ("self", BadRequestException, 400, "SELF_SETTLEMENT"),
        ("payee_outsider", BadRequestException, 400, "PAYEE_NOT_GROUP_MEMBER"),
    ],
)
def test_settlement_checks_group_and_payee_before_reading_debt(
    scenario, exception_type, status_code, error_code
) -> None:
    from app.schemas.settlement import SettlementRequest
    from app.services.settlement_service import validate_settlement

    db = MagicMock()
    payer = User(id=PAYER_ID)
    member = GroupMember(group_id=GROUP_ID, user_id=PAYER_ID)
    db.scalar.side_effect = {
        "outsider": [None, GROUP_ID],
        "missing_group": [None, None],
        "self": [member],
        "payee_outsider": [member, None],
    }[scenario]
    payload = SettlementRequest(
        payee_id=PAYER_ID if scenario == "self" else PAYEE_ID,
        amount=Decimal("1.00"),
    )

    with patch("app.services.settlement_service.get_pairwise_net_debt") as get_net_debt:
        with pytest.raises(exception_type) as error:
            validate_settlement(db, GROUP_ID, current_user=payer, payload=payload)
        get_net_debt.assert_not_called()
    assert error.value.status_code == status_code
    assert error.value.code == error_code


@pytest.mark.parametrize(
    ("amount", "net_debt", "allowed"),
    [("2.00", "3.00", True), ("3.00", "3.00", True), ("3.01", "3.00", False), ("0.01", "0.00", False)],
)
def test_settlement_checks_live_debt_in_the_authenticated_payer_direction(
    amount: str, net_debt: str, allowed: bool
) -> None:
    from app.schemas.settlement import SettlementRequest
    from app.services.settlement_service import validate_settlement

    db = MagicMock()
    db.scalar.side_effect = [
        GroupMember(group_id=GROUP_ID, user_id=PAYER_ID),
        GroupMember(group_id=GROUP_ID, user_id=PAYEE_ID),
    ]
    payload = SettlementRequest(payee_id=PAYEE_ID, amount=Decimal(amount))
    payer = User(id=PAYER_ID)
    with patch("app.services.settlement_service.get_pairwise_net_debt", return_value=Decimal(net_debt)) as get_net_debt:
        if allowed:
            validate_settlement(db, GROUP_ID, current_user=payer, payload=payload)
        else:
            with pytest.raises(BadRequestException) as error:
                validate_settlement(db, GROUP_ID, current_user=payer, payload=payload)
            assert error.value.status_code == 400
            assert error.value.code == "OVER_SETTLEMENT_AMOUNT"
        get_net_debt.assert_called_once_with(db, GROUP_ID, PAYER_ID, PAYEE_ID)
    db.flush.assert_not_called()
    db.commit.assert_not_called()
