"""API contract 1.1–6.1, using only HTTP responses for business assertions."""

from decimal import Decimal


def request(api, method, path, headers=None, *, expected=200, **kwargs):
    response = api.request(method, path, headers=headers, **kwargs)
    assert response.status_code == expected, (method, path, response.status_code, response.text)
    return response


def sign_up(api, email, name):
    credentials = {"email": email, "password": "JourneyTest@123"}
    account = request(
        api, "POST", "auth/register", expected=201, json={**credentials, "full_name": name},
    ).json()
    assert account["wallet"]["balance"] == "0.00"
    tokens = request(api, "POST", "auth/login", json=credentials).json()
    assert tokens["access_token"] and tokens["refresh_token"]
    refreshed = request(
        api, "POST", "auth/refresh", json={"refresh_token": tokens["refresh_token"]},
    ).json()
    assert refreshed["token_type"] == "bearer" and refreshed["expires_in"] > 0
    return account["user"]["id"], {"Authorization": f"Bearer {refreshed['access_token']}"}


def test_group_expenses_to_settlement(api, account_domain):
    admin_id, admin = sign_up(api, f"an@{account_domain}", "An Nguyen")
    email = f"binh@{account_domain}"
    member_id, member = sign_up(api, email, "Binh Tran")

    categories = request(api, "GET", "categories", admin)
    codes = {item["code"]: item["id"] for item in categories.json()["items"]}
    etag = categories.headers["etag"]
    cached = request(api, "GET", "categories", {**admin, "If-None-Match": etag}, expected=304)
    assert cached.content == b"" and cached.headers["etag"] == etag

    group = request(
        api, "POST", "groups", admin, expected=201, json={"name": "Da Lat", "currency": "VND"},
    ).json()
    group_path = f"groups/{group['id']}"
    members = f"{group_path}/members"
    added = request(api, "POST", members, admin, expected=201, json={"email": email})
    assert added.json()["user_id"] == member_id

    def expense(day, title, code, payer, total, mode, shares, amounts):
        splits = [{"user_id": admin_id}, {"user_id": member_id}]
        if shares:
            field = {"EXACT": "amount", "PERCENTAGE": "percentage"}[mode]
            for split, share in zip(splits, shares, strict=True):
                split[field] = share
        payload = {
            "title": title, "category_id": codes[code], "paid_by_user_id": payer,
            "expense_date": f"2026-12-{day:02d}T12:00:00Z", "total_amount": total,
            "split_type": mode, "splits": splits,
        }
        created = request(
            api, "POST", f"{group_path}/expenses", admin, expected=201, json=payload,
        ).json()
        assert created["split_type"] == mode and created["total_amount"] == total
        assert {s["user_id"]: s["amount"] for s in created["splits"]} == {
            admin_id: amounts[0], member_id: amounts[1],
        }
        return created["id"]

    lunch = expense(1, "Lunch", "FOOD", admin_id, "100.01", "EQUAL", None, ("50.01", "50.00"))
    taxi = expense(2, "Taxi", "TRANSPORT", member_id, "40.00", "EXACT",
                   ("15.00", "25.00"), ("15.00", "25.00"))
    dinner = expense(3, "Dinner", "FOOD", admin_id, "80.00", "PERCENTAGE",
                     ("25.00", "75.00"), ("20.00", "60.00"))

    def filtered_ids(**params):
        page = request(api, "GET", f"{group_path}/expenses", member, params=params).json()
        assert page["meta"]["total_items"] == len(page["items"])
        return [item["id"] for item in page["items"]]

    assert filtered_ids(user_id=member_id) == [taxi]
    assert filtered_ids(category_id=codes["FOOD"]) == [dinner, lunch]
    assert filtered_ids(from_date="2026-12-02T00:00:00Z", to_date="2026-12-03T00:00:00Z") == [taxi]

    def monthly(headers, status, count, food):
        result = request(
            api, "GET", f"{group_path}/analytics/monthly", headers, params={"year": 2026, "month": 12},
        )
        assert result.headers["X-Cache-Status"] == status
        report = result.json()
        assert report["total_expenses_count"] == count
        assert Decimal(report["total_amount"]) == Decimal(food) + Decimal("40.00")
        assert {row["category_id"]: row["amount"] for row in report["categories"]} == {
            codes["FOOD"]: food, codes["TRANSPORT"]: "40.00",
        }
        return report

    first = monthly(admin, "MISS", 3, "180.01")
    assert monthly(member, "HIT", 3, "180.01") == first
    expense(4, "Coffee", "FOOD", admin_id, "10.00", "EQUAL", None, ("5.00", "5.00"))
    monthly(member, "MISS", 4, "190.01")

    def wallet(headers):
        return request(api, "GET", "wallets/me", headers).json()

    def ledger(headers):
        return request(api, "GET", "wallets/me/ledger", headers).json()["items"]

    assert wallet(admin)["balance"] == wallet(member)["balance"] == "0.00"
    deposit = request(api, "POST", "wallets/top-up", member, json={
        "amount": "120.00", "reference_note": "Trip",
    }).json()
    assert deposit["balance"] == wallet(member)["balance"] == "120.00"
    original, = ledger(member)
    assert original["id"] == deposit["ledger_entry_id"]
    assert original["transaction_type"] == "DEPOSIT" and original["amount"] == "120.00"
    assert (original["balance_before"], original["balance_after"]) == ("0.00", "120.00")
    assert ledger(admin) == []

    # Binh owes 50 + 60 + 5, offset by An's 15 share of the taxi.
    balances = f"{group_path}/balances"
    debt, = request(api, "GET", balances, member).json()["debts"]
    assert debt["from_user"]["id"] == member_id and debt["to_user"]["id"] == admin_id
    assert debt["amount"] == "100.00"
    removal = f"{members}/{member_id}"
    blocked = request(api, "DELETE", removal, admin, expected=400)
    assert blocked.json()["error"]["code"] == "MEMBER_HAS_UNSETTLED_DEBT"
    settlement = request(api, "POST", f"{group_path}/settle", member, json={
        "payee_id": admin_id, "amount": debt["amount"],
    }).json()
    assert settlement["payer_user_id"] == member_id and settlement["payee_user_id"] == admin_id
    assert settlement["amount"] == debt["amount"]
    assert request(api, "GET", balances, admin).json()["debts"] == []
    sender, receiver = wallet(member), wallet(admin)
    assert sender["balance"] == settlement["sender_new_balance"] == "20.00"
    assert receiver["balance"] == "100.00"

    outgoing, previous = ledger(member)
    incoming, = ledger(admin)
    assert previous == original
    assert len({entry["id"] for entry in (incoming, outgoing, previous)}) == 3
    for entry, account, kind, before in (
        (outgoing, sender, "SETTLEMENT_OUT", original["balance_after"]),
        (incoming, receiver, "SETTLEMENT_IN", "0.00"),
    ):
        assert entry["transaction_type"] == kind and entry["wallet_id"] == account["wallet_id"]
        assert entry["reference_id"] == settlement["settlement_id"]
        assert entry["amount"] == settlement["amount"]
        assert (entry["balance_before"], entry["balance_after"]) == (before, account["balance"])

    request(api, "DELETE", removal, admin, expected=204)
    request(api, "GET", balances, member, expected=403)
    assert ledger(member) == [outgoing, original]
    assert ledger(admin) == [incoming]
