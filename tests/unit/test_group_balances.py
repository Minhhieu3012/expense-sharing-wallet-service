from decimal import Decimal
from uuid import UUID

from fastapi.testclient import TestClient

from app.main import app
from app.services.group_balances_service import calculate_pairwise_net_debts


def test_pairwise_debts_offset_expenses_and_settlements_in_both_directions() -> None:
    alice, bob, charlie = (UUID(int=index) for index in range(1, 4))
    expenses = [
        (charlie, bob, Decimal("5.00")),
        (bob, alice, Decimal("10.23")),
        (alice, bob, Decimal("3.20")),
        (alice, charlie, Decimal("4.00")),
        (alice, alice, Decimal("99.99")),
    ]
    settlements = [
        (bob, alice, Decimal("2.01")),
        (alice, bob, Decimal("1.02")),
        (charlie, bob, Decimal("5.00")),
    ]
    expected = [(alice, charlie, Decimal("4.00")), (bob, alice, Decimal("6.04"))]

    assert calculate_pairwise_net_debts(expenses, settlements) == expected
    assert calculate_pairwise_net_debts(reversed(expenses), reversed(settlements)) == expected


def test_pairwise_debts_keep_direct_pairs_and_drop_fully_paid_balances() -> None:
    alice, bob, charlie, diana = (UUID(int=index) for index in range(1, 5))
    expenses = [
        (alice, bob, Decimal("10.00")),
        (bob, charlie, Decimal("10.00")),
        (charlie, diana, Decimal("7.25")),
    ]
    settlements = [(charlie, diana, Decimal("7.25"))]

    assert calculate_pairwise_net_debts([], []) == []
    assert calculate_pairwise_net_debts(expenses, settlements) == expenses[:2]


def test_group_balances_endpoint_requires_a_bearer_token() -> None:
    client = TestClient(app)
    response = client.get(f"/api/v1/groups/{UUID(int=1)}/balances")
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "UNAUTHORIZED"
