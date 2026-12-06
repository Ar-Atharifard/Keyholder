"""Verify exact bank matching and retry-safe renewal."""

import os
import secrets
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr

from keyholder import checkout
from keyholder.backends.base import UpstreamError
from keyholder.backends.marzban import MarzbanBackend
from keyholder.checkout import GIB, renewal_target
from keyholder.config import Settings
from keyholder.main import create_app
from keyholder.models import Backend, Base
from tests.support import ADMIN_KEY, HEADERS

CHECKOUT_KEY = "isolated-synthetic-checkout-key-aaaaaaaaaaaaaaaa"
BOT = {"Authorization": "Bearer " + CHECKOUT_KEY}
ACTOR = "100012345678"
OTHER = "100012345679"


@pytest.mark.parametrize("engine", ["sqlite", "postgresql"])
def test_checkout_lost_panel_response_preserves_one_charge(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, engine: str
) -> None:
    database_url = f"sqlite:///{tmp_path / 'checkout.db'}"
    if engine == "postgresql":
        database_url = os.getenv("TEST_POSTGRESQL_CHECKOUT_URL", "")
        if not database_url:
            pytest.skip("Set TEST_POSTGRESQL_CHECKOUT_URL to an empty test database")
    conf = Settings(
        admin_key=SecretStr(ADMIN_KEY),
        checkout_key=SecretStr(CHECKOUT_KEY),
        checkout_bot_username="example_checkout_bot",
        checkout_price_toman_per_gib=20_000,
        checkout_quota_gib=(5, 10),
        checkout_card_number=SecretStr("1234567812345678"),
        checkout_card_owner="Synthetic Owner",
        database_url=database_url,
    )
    app = create_app(conf)
    Base.metadata.create_all(app.state.engine)
    with app.state.sessions.begin() as db:
        db.add(Backend(id="marzban-default", provider="marzban", config_ref="default"))

    clock = [datetime.now(UTC).replace(microsecond=0)]
    monkeypatch.setattr(checkout, "now", lambda: clock[0])
    monkeypatch.setattr(secrets, "choice", lambda values: values[0])
    original_expiry = int(clock[0].timestamp()) + 45 * 86400
    old = {
        "username": "alice",
        "status": "active",
        "data_limit": 12 * GIB,
        "used_traffic": 3 * GIB,
        "expire": original_expiry,
        "inbounds": {},
    }
    panel = old.copy()
    writes: list[dict[str, Any]] = []

    async def login(_: MarzbanBackend) -> None:
        pass

    async def request(_: MarzbanBackend, method: str, path: str, **kwargs: Any) -> httpx.Response:
        assert path in {"/api/user/alice", "/api/user/bob"}
        if method == "PUT":
            assert path.endswith("/alice")
            writes.append(kwargs["json"])
            panel.update(kwargs["json"])
            raise UpstreamError("reply lost after commit")
        return httpx.Response(200, json=panel)

    monkeypatch.setattr(MarzbanBackend, "login", login)
    monkeypatch.setattr(MarzbanBackend, "request", request)
    with TestClient(app) as client:

        def operator(operation: str, **args: Any) -> httpx.Response:
            return cast(
                httpx.Response,
                client.post(
                    "/admin/operations",
                    headers=HEADERS,
                    json={"operation": operation, "args": args},
                ),
            )

        created = client.post(
            "/admin/customers",
            headers=HEADERS,
            json={"name": "Synthetic Alice", "upstream_username": "alice"},
        )
        assert created.status_code == 201
        assert client.get(f"/checkout/session/{ACTOR}", headers=HEADERS).status_code == 401
        assert client.get("/admin/customers", headers=BOT).status_code == 401
        assert client.get(f"/checkout/session/{ACTOR}", headers=BOT).status_code == 404
        invitation = operator("checkout-invite", customer=created.json()["subscription_url"])
        assert invitation.status_code == 200, invitation.text
        token = invitation.json()["result"]["invite"].split("start=")[1]
        link = {"telegram_id": ACTOR, "language": "fa", "code": token}
        assert client.post("/checkout/link", headers=BOT, json=link).status_code == 200
        assert (
            client.post(
                "/checkout/link", headers=BOT, json={**link, "telegram_id": OTHER}
            ).status_code
            == 404
        )
        quote = {"telegram_id": ACTOR, "quota_gib": 5, "price_toman": 100_000}
        assert (
            client.post(
                "/checkout/orders", headers=BOT, json={**quote, "price_toman": 1}
            ).status_code
            == 409
        )
        order = client.post("/checkout/orders", headers=BOT, json=quote).json()
        identifier = order["id"]
        assert order["card"] == "1234567812345678"
        assert client.get(f"/checkout/orders/{identifier}/{OTHER}", headers=BOT).status_code == 404
        assert order["total_toman"] == 99_001
        assert order["quoted_toman"] == 100_000
        assert operator("checkout-notices").json()["result"][0]["total_toman"] == 99_001
        assert (
            client.post(
                "/checkout/screen", headers=BOT, json={"telegram_id": ACTOR, "message_id": 77}
            ).status_code
            == 200
        )
        bank = {
            "order_id": identifier,
            "reference": "bank100",
            "amount_toman": order["total_toman"],
            "received_at": order["issued_at"],
        }
        assert (
            operator(
                "checkout-approve", **{**bank, "amount_toman": order["quoted_toman"]}
            ).status_code
            == 409
        )
        assert (
            operator("checkout-approve", **{**bank, "received_at": order["expires_at"]}).status_code
            == 409
        )
        assert (
            client.post(
                f"/checkout/orders/{identifier}/paid", headers=BOT, json={"telegram_id": OTHER}
            ).status_code
            == 404
        )
        assert (
            client.post(
                f"/checkout/orders/{identifier}/paid", headers=BOT, json={"telegram_id": ACTOR}
            ).json()["status"]
            == "review"
        )
        assert (
            client.post(
                f"/admin/payments/{identifier}/confirm",
                headers={**HEADERS, "Idempotency-Key": "bypass-synthetic-approval"},
                json={"reason": "Tried the manual ledger path"},
            ).status_code
            == 409
        )
        assert not writes
        # The owner can reconcile an in-window transfer after an invoice expires.
        clock[0] += timedelta(hours=2)
        decision = operator("checkout-approve", **bank)
        assert decision.status_code == 200, decision.text
        assert decision.json()["result"]["retry"] is True
        assert writes == [{"data_limit": 17 * GIB, "expire": original_expiry, "status": "active"}]
        for _ in range(2):
            result = operator("checkout-approve", **{**bank, "reference": "BANK100"})
            assert result.json()["result"]["status"] == "applied", result.text
        assert len(writes) == 1
        assert len(client.get("/admin/purchases", headers=HEADERS).json()) == 1
        payment = client.get(f"/admin/payments/{identifier}", headers=HEADERS).json()
        assert payment["status"] == "confirmed" and payment["amount"] == "990010"
        buyer_notices = client.get("/checkout/notices", headers=BOT).json()
        assert [(row["telegram_id"], row["status"]) for row in buyer_notices] == [
            (ACTOR, "applied"),
        ]
        dashboard = client.get(f"/checkout/session/{ACTOR}", headers=BOT).json()
        assert (dashboard["language"], dashboard["message_id"]) == ("fa", 77)

        # Amounts are held through settlement even after approval or cancellation.
        bob = client.post(
            "/admin/customers",
            headers=HEADERS,
            json={"name": "Synthetic Bob", "upstream_username": "bob"},
        )
        assert bob.status_code == 201
        invitation = operator("checkout-invite", customer="bob").json()["result"]["invite"]
        assert (
            client.post(
                "/checkout/link",
                headers=BOT,
                json={
                    "telegram_id": OTHER,
                    "language": "en",
                    "code": invitation.split("start=")[1],
                },
            ).status_code
            == 200
        )
        with ThreadPoolExecutor(max_workers=2) as pool:
            second, parallel = pool.map(
                lambda actor: client.post(
                    "/checkout/orders", headers=BOT, json={**quote, "telegram_id": actor}
                ).json(),
                (ACTOR, OTHER),
            )
        assert {second["total_toman"], parallel["total_toman"]} == {99_002, 99_003}
        cancelled = client.post(
            f"/checkout/orders/{second['id']}/cancel", headers=BOT, json={"telegram_id": ACTOR}
        )
        assert cancelled.json()["status"] == "cancelled"
        third = client.post("/checkout/orders", headers=BOT, json=quote).json()
        assert third["total_toman"] == 99_004
        clock[0] += timedelta(hours=26)
        fourth = client.post("/checkout/orders", headers=BOT, json=quote).json()
        assert fourth["total_toman"] == order["total_toman"]
        fresh_bank = {**bank, "order_id": fourth["id"], "received_at": fourth["issued_at"]}
        assert operator("checkout-approve", **fresh_bank).status_code == 409
        assert (
            operator(
                "checkout-approve", **{**fresh_bank, "received_at": order["issued_at"]}
            ).status_code
            == 409
        )
        assert len(writes) == 1

        # Once an amount can be reused, an old Telegram button cannot approve it.
        assert operator("checkout-approve-tap", order_id=third["id"]).status_code == 409
        tap = operator("checkout-approve-tap", order_id=fourth["id"])
        assert tap.status_code == 200, tap.text
        assert tap.json()["result"]["retry"]
        for _ in range(2):
            result = operator("checkout-approve-tap", order_id=fourth["id"])
            assert result.json()["result"]["status"] == "applied"
        assert len(writes) == 2
        assert len(client.get("/admin/purchases", headers=HEADERS).json()) == 2
        row = client.get(f"/admin/payments/{fourth['id']}", headers=HEADERS).json()
        assert row["status"] == "confirmed" and row["reference"] is None
        assert "approval time" in row["notes"]


def test_expired_plan_starts_with_purchased_allowance_without_reset() -> None:
    prior = {"status": "expired", "data_limit": 20 * GIB, "used_traffic": 7 * GIB, "expire": 900}
    assert renewal_target(prior, 5 * GIB, 1000) == {
        "data_limit": 12 * GIB,
        "expire": 1000 + 30 * 86400,
    }
