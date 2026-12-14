import os
import secrets
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from cryptography.fernet import Fernet
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import func, select

from keyholder import shop
from keyholder.backends.base import UpstreamError
from keyholder.billing_models import Allocation, Payment, Purchase
from keyholder.checkout_models import ShopOrder
from keyholder.config import Settings
from keyholder.main import create_app
from keyholder.models import Backend, Base, Customer, now
from tests.support import ADMIN_KEY, HEADERS
from tests.test_billing import write

KEY = "synthetic-customer-shop-test-key-" + "z" * 24
BOT = {"Authorization": f"Bearer {KEY}"}


@pytest.mark.parametrize("engine", ["sqlite", "postgresql"])
def test_manual_checkout_and_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, engine: str
) -> None:
    database_url = f"sqlite:///{tmp_path / 'shop.db'}"
    if engine == "postgresql":
        database_url = os.getenv("TEST_POSTGRESQL_SHOP_URL", "")
        if not database_url:
            pytest.skip("Set TEST_POSTGRESQL_SHOP_URL to an empty isolated test database")

    config = Settings(
        _env_file=None,  # type: ignore[call-arg]
        admin_key=SecretStr(ADMIN_KEY),
        checkout_key=SecretStr(KEY),
        token_encryption_key=SecretStr(Fernet.generate_key().decode()),
        checkout_bot_username="example_checkout_bot",
        checkout_shop_plans={10: 80_000},
        checkout_card_number=SecretStr("1234567812345678"),
        checkout_card_owner="Synthetic Owner",
        database_url=database_url,
        rate_limit_per_minute=1000,
    )
    app = create_app(config)
    Base.metadata.create_all(app.state.engine)
    with app.state.sessions.begin() as db:
        db.add(Backend(id="marzban-default", provider="marzban", config_ref="default"))
    panel: dict[str, dict[str, Any]] = {}
    panel_down = False

    def panel_call(
        app: FastAPI, operation: str, backend: str, username: str, **args: Any
    ) -> dict[str, Any]:
        if panel_down:
            raise UpstreamError("Synthetic panel outage")
        if operation == "shop-username-available":
            return {"available": username not in panel}
        if operation == "sale-activate":
            if username not in panel:
                panel[username] = {
                    "status": "active",
                    "data_limit": args["quota_bytes"],
                    "used_traffic": 1,
                    "expire": args["expires_at"],
                }
                raise UpstreamError("Synthetic lost response")
            return {}
        if operation == "checkout-read":
            return dict(panel[username])
        assert operation == "checkout-write"
        panel[username].update(args["plan"]["target"])
        return {"applied": True}

    monkeypatch.setattr(shop, "panel_call", panel_call)
    actor, referrer = {"telegram_id": "100001"}, {"telegram_id": "100002"}
    with TestClient(app) as client:

        def post(path: str, body: dict[str, Any]) -> Any:
            response = client.post("/checkout/shop" + path, headers=BOT, json=body)
            assert response.status_code == 200, response.text
            return response.json()

        def admin(operation: str, **args: Any) -> Any:
            response = client.post(
                "/admin/operations",
                headers=HEADERS,
                json={
                    "operation": operation,
                    "args": args,
                },
            )
            assert response.status_code == 200, response.text
            return response.json()["result"]

        post("/start", {**referrer, "language": "en"})
        invite = client.get("/checkout/shop/wallet/100002", headers=BOT).json()["invite"]
        post("/start", {**actor, "language": "fa", "referral_code": invite.split("ref_")[1]})
        assert admin("checkout-promos", code="SAVE", percent=10)["enabled"]
        draft = post("/orders", {**actor, "kind": "new", "quota_gib": 10, "username": "buyer"})
        assert draft["username"].startswith("buyer") and len(draft["username"]) == 10
        assert draft["total_toman"] == 56_000
        root = "/orders/" + draft["id"]
        assert post(root + "/promo", {**actor, "code": "save"})["total_toman"] == 50_400
        assert post(root + "/issue", actor)["status"] == "awaiting"
        assert not admin("checkout-notices")
        response = client.post(
            "/checkout/shop" + root + "/receipt",
            headers=BOT,
            json={
                **referrer,
                "text": "synthetic bank reference",
            },
        )
        assert response.status_code == 404
        assert (
            post(root + "/receipt", {**actor, "text": "synthetic bank reference"})["status"]
            == "review"
        )
        assert admin("checkout-notices")[0]["id"] == draft["id"]
        with app.state.sessions() as db:
            assert db.scalar(select(func.count(Customer.id))) == 0
            assert db.scalar(select(func.count(Payment.id))) == 0
        assert not panel
        panel_down = True
        assert admin("checkout-approve-tap", order_id=draft["id"])["status"] == "applying"
        with app.state.sessions() as db:
            payment = db.scalar(select(Payment))
            allocation = db.scalar(select(Allocation))
            assert payment.status == "confirmed"
            assert (
                write(
                    client, f"payments/{payment.id}/void", {"reason": "Synthetic correction"}
                ).status_code
                == 409
            )
            assert (
                write(
                    client,
                    f"allocations/{allocation.id}/reverse",
                    {"reason": "Synthetic correction"},
                ).status_code
                == 409
            )
        panel_down = False
        app.state.settings = Settings.model_validate(
            {**config.model_dump(), "checkout_shop_plans": {}}
        )
        for expected in ("applying", "applied"):
            with app.state.sessions.begin() as db:
                db.get(ShopOrder, draft["id"]).retry_at = now()
            shop.retry_one(app)
            assert admin("checkout-show", order_id=draft["id"])["status"] == expected
        assert (
            client.post(
                "/checkout/shop/orders", headers=BOT, json={**actor, "kind": "trial"}
            ).status_code
            == 409
        )
        app.state.settings = config
        assert admin("checkout-approve-tap", order_id=draft["id"])["status"] == "applied"
        service = client.get("/checkout/shop/services/100001", headers=BOT).json()[0]
        assert client.get("/checkout/shop/services/100002", headers=BOT).json() == []
        assert client.get("/checkout/shop/wallet/100002", headers=BOT).json()["toman"] == 5040
        renew = post(
            "/orders", {**actor, "kind": "renew", "quota_gib": 10, "service": service["id"]}
        )
        root = "/orders/" + renew["id"]
        post(root + "/issue", actor)
        post(root + "/receipt", {**actor, "text": "another bank reference"})
        assert admin("checkout-approve-tap", order_id=renew["id"])["status"] == "applied"
        assert client.get("/checkout/shop/services/100001", headers=BOT).json() == [service]
        assert client.get("/checkout/shop/wallet/100002", headers=BOT).json()["toman"] == 13_040
        assert panel[draft["username"]]["data_limit"] == 20 * 1024**3
        with app.state.sessions() as db:
            assert db.scalar(select(func.count(Customer.id))) == 1
            assert db.scalar(select(func.count(Payment.id))) == 2
            assert db.scalar(select(func.count(Purchase.id))) == 2

        invite_shop_service = client.post(
            "/admin/operations",
            headers=HEADERS,
            json={"operation": "checkout-invite", "args": {"customer": service["id"]}},
        )
        assert invite_shop_service.status_code == 409

        trial = post("/orders", {**referrer, "kind": "trial"})
        start_trial = "/orders/" + trial["id"] + "/trial"
        assert post(start_trial, referrer)["status"] == "applying"
        assert post(start_trial, referrer)["status"] == "applied"
        assert panel[trial["username"]]["data_limit"] == 1024**3
        assert (
            client.post(
                "/checkout/shop/orders", headers=BOT, json={**referrer, "kind": "trial"}
            ).status_code
            == 409
        )
        draft = post("/orders", {**referrer, "kind": "new", "quota_gib": 10, "username": "other"})
        assert draft["total_toman"] == 56_000  # The trial does not use up the first-sale discount.
        root = "/orders/" + draft["id"]
        post(root + "/issue", referrer)
        image = {"file_id": "test_file", "file_unique_id": "test_image", "file_size": 2999999}
        assert post(root + "/receipt", {**referrer, **image})["status"] == "review"
        assert admin("checkout-notices")[0]["receipt"] == {"file_id": "test_file"}
        admin("checkout-notice-result", notice_id=draft["id"], sent=False)
        assert admin("checkout-notices") == []
        with app.state.sessions.begin() as db:
            db.get(ShopOrder, draft["id"]).owner_notice_retry_at = now()
        assert admin("checkout-notices")[0]["id"] == draft["id"]
        assert admin("checkout-cancel", order_id=draft["id"])["status"] == "cancelled"
        with app.state.sessions() as db:
            assert db.scalar(select(func.count(Customer.id))) == 2  # Paid service and trial.
            assert db.scalar(select(func.count(Payment.id))) == 2

        # An old order must not disclose a token after ownership changes.
        legacy = client.post(
            "/admin/customers",
            headers=HEADERS,
            json={"name": "Legacy", "upstream_username": "legacy"},
        ).json()["customer"]
        panel["legacy"] = {
            "status": "active",
            "data_limit": 1024**3,
            "used_traffic": 1,
            "expire": int(now().timestamp()) + 3600,
        }
        bind = admin("checkout-invite", customer=legacy["id"])["invite"].split("start=")[1]
        assert (
            client.post(
                "/checkout/link",
                headers=BOT,
                json={**actor, "language": "en", "code": bind},
            ).status_code
            == 200
        )
        renew = post(
            "/orders", {**actor, "kind": "renew", "quota_gib": 10, "service": legacy["id"]}
        )
        root = "/orders/" + renew["id"]
        post(root + "/issue", actor)
        assert (
            client.post(
                "/admin/operations",
                headers=HEADERS,
                json={"operation": "checkout-unlink", "args": {"customer": legacy["id"]}},
            ).status_code
            == 409
        )
        post(root + "/receipt", {**actor, "text": "legacy bank reference"})
        assert admin("checkout-approve-tap", order_id=renew["id"])["status"] == "applied"
        admin("checkout-unlink", customer=legacy["id"])
        notices = client.get("/checkout/shop/notices", headers=BOT).json()
        old_notice = next(row for row in notices if row["id"] == renew["id"])
        assert "subscription_url" not in old_notice
        assert client.get("/checkout/shop/services/100001", headers=BOT).json() == [service]

        monkeypatch.setattr(secrets, "randbelow", lambda _: 12345)
        offer = {"kind": "new", "quota_gib": 10, "username": "unused"}
        abandoned = post("/orders", {**actor, **offer})
        with app.state.sessions.begin() as db:
            db.get(ShopOrder, abandoned["id"]).expires_at = now() - timedelta(seconds=1)
        assert (
            client.get("/checkout/shop/session/100001", headers=BOT).json()["order"]["status"]
            == "quote_expired"
        )
        reclaimed = post("/orders", {**referrer, **offer})
        assert reclaimed["username"] == abandoned["username"] == "unused12345"

        app.state.limiter.limit = 1
        post("/start", {"telegram_id": "100003", "language": "en"})
        assert client.get("/checkout/shop/session/100003", headers=BOT).status_code == 429
        assert client.get("/checkout/shop/session/100004", headers=BOT).status_code == 200
        for _ in range(2):
            assert client.get("/checkout/shop/notices", headers=BOT).status_code == 200
