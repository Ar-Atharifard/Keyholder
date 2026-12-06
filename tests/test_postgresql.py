"""Run against a dedicated empty PostgreSQL database when explicitly configured."""

import base64
import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from uuid import uuid4

import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from pydantic import SecretStr

from keyholder.config import Settings
from keyholder.database_transfer import check_schema, copy_snapshot
from keyholder.db import make_database
from keyholder.main import create_app
from tests.support import ADMIN_KEY, HEADERS, FakeBackend, backup_database
from tests.test_billing import customer, payment, write


def test_postgresql_transfer_and_ledger(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    target = os.getenv("TEST_POSTGRESQL_URL")
    if not target:
        pytest.skip("Set TEST_POSTGRESQL_URL to a dedicated empty PostgreSQL database")
    config = Config(str(Path(__file__).resolve().parents[1] / "alembic.ini"))
    monkeypatch.setenv("KEYHOLDER_ADMIN_KEY", ADMIN_KEY)
    source = tmp_path / "original.db"
    sqlite_url = f"sqlite:///{source}"
    monkeypatch.setenv("KEYHOLDER_DATABASE_URL", sqlite_url)
    command.upgrade(config, "head")

    def application(url: str) -> TestClient:
        app = create_app(
            Settings(
                admin_key=SecretStr(ADMIN_KEY),
                token_encryption_key=SecretStr(base64.urlsafe_b64encode(b"x" * 32).decode()),
                database_url=url,
            )
        )
        return TestClient(app)

    with application(sqlite_url) as client:
        response = client.post(
            "/admin/customers",
            headers=HEADERS,
            json={"name": "مصطفی", "upstream_username": "alice", "telegram": "123456789"},
        )
        assert response.status_code == 201
        identity = response.json()
        cid = identity["customer"]["id"]
        p = payment(client, cid)
        referee = customer(client, "friend")
        referral = write(client, "referrals", {"customer_id": referee, "referrer_id": cid}).json()
        payment(client, referee)
        gift_response = write(
            client,
            "gifts",
            {"referrer_id": cid, "description": "Delivered 5 GB", "referral_ids": [referral["id"]]},
        )
        assert gift_response.status_code == 201
        gifts = client.get("/admin/gifts", headers=HEADERS).json()
        purchase = write(
            client, "purchases", {"customer_id": cid, "description": "30 days", "amount": "1000"}
        ).json()

    command.downgrade(config, "0005")
    snapshot = tmp_path / "snapshot.db"
    backup_database(source, snapshot)
    monkeypatch.setenv("KEYHOLDER_DATABASE_URL", f"sqlite:///{snapshot}")
    command.upgrade(config, "head")
    monkeypatch.setenv("KEYHOLDER_DATABASE_URL", target)
    command.upgrade(config, "head")
    command.check(config)
    counts = copy_snapshot(snapshot, target)
    assert counts["customers"] == counts["payments"] == 2
    assert counts["purchases"] == counts["gift_referrals"] == 1
    with pytest.raises(ValueError, match="application data"):
        copy_snapshot(snapshot, target)

    with application(target) as client:
        client.app.state.backends = {"marzban-default": FakeBackend()}  # type: ignore[attr-defined]
        result = client.get(f"/admin/customers/{cid}/subscription", headers=HEADERS)
        assert result.json()["subscription_url"] == identity["subscription_url"]
        assert client.get(f"/s/{identity['token']}").status_code == 200
        assert client.get(f"/admin/payments/{p['id']}", headers=HEADERS).json() == p
        assert client.get("/admin/gifts", headers=HEADERS).json() == gifts

        endpoint = f"payments/{p['id']}/allocations"
        data = {"purchase_id": purchase["id"], "amount": "900"}
        key = str(uuid4())
        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(lambda _: write(client, endpoint, data, key), range(3)))
        assert all(r.status_code == 201 and r.json() == results[0].json() for r in results)
        assert write(client, endpoint, data).status_code == 409


def test_transfer_refuses_unmodeled_columns(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = Config(str(Path(__file__).resolve().parents[1] / "alembic.ini"))
    url = f"sqlite:///{tmp_path / 'schema.db'}"
    monkeypatch.setenv("KEYHOLDER_ADMIN_KEY", ADMIN_KEY)
    monkeypatch.setenv("KEYHOLDER_DATABASE_URL", url)
    command.upgrade(config, "head")
    engine, _ = make_database(url)
    try:
        with engine.begin() as db:
            check_schema(db)
            db.exec_driver_sql("ALTER TABLE customers ADD COLUMN local_note TEXT")
            with pytest.raises(ValueError, match="Unexpected database columns in customers"):
                check_schema(db)
    finally:
        engine.dispose()
