"""A paid sale can survive a lost panel response without duplicate financial writes."""

from typing import Any, cast
from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient

from keyholder.backends.marzban import MarzbanBackend
from tests.support import HEADERS


def operation(client: TestClient, name: str, **args: Any) -> httpx.Response:
    return cast(
        httpx.Response,
        client.post("/admin/operations", headers=HEADERS, json={"operation": name, "args": args}),
    )


def test_sale_reconciles_a_lost_create_response(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    from keyholder.backends.base import UpstreamError

    panel: dict[str, Any] = {}
    attempts = 0

    async def login(_: MarzbanBackend) -> None:
        pass

    async def request(_: MarzbanBackend, method: str, path: str, **kwargs: Any) -> httpx.Response:
        nonlocal attempts
        if method == "POST":
            attempts += 1
            panel.update(kwargs["json"])
            raise UpstreamError("Simulated lost response")
        if path == "/api/user/alice":
            return httpx.Response(200, json=panel) if panel else httpx.Response(404)
        if path == "/api/inbounds":
            return httpx.Response(200, json={"vless": [{"tag": "VLESS REALITY"}]})
        if path == "/api/hosts":
            return httpx.Response(200, json={"VLESS REALITY": [{"remark": "Default"}]})
        raise AssertionError(path)

    monkeypatch.setattr(MarzbanBackend, "login", login)
    monkeypatch.setattr(MarzbanBackend, "request", request)
    client.app.state.settings.default_inbound_tags = ("VLESS REALITY",)  # type: ignore[attr-defined]
    key = str(uuid4())
    args = {
        "customer": "alice",
        "amount": "100000",
        "unit": "toman",
        "quota": "20",
        "days": 30,
        "receiving_account": "bank",
        "reference": "TEST-1",
        "key": key,
        "confirmed": True,
    }
    first = operation(client, "sale-new", **args)
    assert first.status_code == 200, first.text
    state = first.json()["result"]
    assert state["status"] == "activation_pending"
    assert state["outstanding"] == "0"
    assert "subscription_url" not in state
    assert client.get("/admin/payments", headers=HEADERS).json()[0]["amount"] == "1000000"
    resumed = operation(client, "sale-resume", id=key)
    assert resumed.status_code == 200, resumed.text
    activated = resumed.json()["result"]
    assert activated["status"] == "activated", activated
    assert "/s/" in activated["subscription_url"]
    assert operation(client, "sale-new", **args).json()["result"] == activated
    assert operation(client, "sale-new", **{**args, "amount": "200000"}).status_code == 409
    assert panel["data_limit"] == 20 * 1024**3
    assert attempts == 1
    assert len(client.get("/admin/payments", headers=HEADERS).json()) == 1


def test_sale_rejects_partial_payment_before_creating_new_customer(client: TestClient) -> None:
    response = operation(
        client,
        "sale-new",
        customer="alice",
        quota="20",
        days=30,
        amount="100",
        received="99",
        receiving_account="bank",
        key=str(uuid4()),
        confirmed=True,
    )
    assert response.status_code == 422
    assert client.get("/admin/customers", headers=HEADERS).json() == []


def test_existing_sale_allocates_only_received_funds(client: TestClient) -> None:
    from tests.support import create

    customer = create(client)["customer"]
    assert isinstance(customer, dict)
    result = operation(
        client,
        "sale-record",
        customer=customer["id"],
        quota="10",
        days=30,
        amount="100",
        received="60",
        unit="toman",
        receiving_account="bank",
        key=str(uuid4()),
        confirmed=True,
    )
    assert result.status_code == 200, result.text
    sale = result.json()["result"]
    assert sale["status"] == "recorded"
    assert sale["outstanding"] == "400"
    assert sale["unallocated"] == "0"
    assert operation(client, "sale-list").json()["result"]["sales"] == [sale]
