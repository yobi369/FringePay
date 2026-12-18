from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from fringepay.config import get_settings
from fringepay.domain import Money
from fringepay.main import app
from fringepay.persistence import Database, PaymentRepository
from fringepay.service import CreatePayment


@pytest.fixture
def api_client(tmp_path: Path, monkeypatch):
    database_url = f"sqlite+aiosqlite:///{tmp_path / 'payment-list-api.db'}"
    monkeypatch.setenv("FRINGEPAY_DATABASE_URL", database_url)
    get_settings.cache_clear()
    with TestClient(app) as client:
        yield client
    get_settings.cache_clear()


def _create_payment(client: TestClient, key: str, reference: str) -> dict:
    response = client.post(
        "/v1/payments",
        headers={
            "X-API-Key": "local-development-key",
            "Idempotency-Key": key,
        },
        json={"amount_minor": 1000, "currency": "KES", "reference": reference},
    )
    assert response.status_code == 202
    return response.json()


def test_payment_list_returns_bounded_pages_and_total(api_client: TestClient) -> None:
    _create_payment(api_client, "list-key-1", "list-order-1")
    _create_payment(api_client, "list-key-2", "list-order-2")
    _create_payment(api_client, "list-key-3", "list-order-3")

    first_page = api_client.get(
        "/v1/payments?limit=2&offset=0",
        headers={"X-API-Key": "local-development-key"},
    )
    second_page = api_client.get(
        "/v1/payments?limit=2&offset=2",
        headers={"X-API-Key": "local-development-key"},
    )

    assert first_page.status_code == 200
    assert first_page.json()["limit"] == 2
    assert first_page.json()["offset"] == 0
    assert first_page.json()["total"] == 3
    assert len(first_page.json()["items"]) == 2
    assert second_page.status_code == 200
    assert second_page.json()["total"] == 3
    assert len(second_page.json()["items"]) == 1
    assert {
        item["id"] for item in first_page.json()["items"] + second_page.json()["items"]
    } == {
        _create_payment(api_client, "list-key-4", "list-order-4")["id"],
        first_page.json()["items"][0]["id"],
        first_page.json()["items"][1]["id"],
        second_page.json()["items"][0]["id"],
    } - {_create_payment(api_client, "list-key-5", "list-order-5")["id"]}


def test_payment_list_can_filter_by_status(api_client: TestClient) -> None:
    _create_payment(api_client, "filter-key-1", "filter-order-1")
    _create_payment(api_client, "filter-key-2", "filter-order-2")

    response = api_client.get(
        "/v1/payments?status=pending",
        headers={"X-API-Key": "local-development-key"},
    )

    assert response.status_code == 200
    assert response.json()["total"] == 2
    assert all(item["status"] == "pending" for item in response.json()["items"])


@pytest.mark.parametrize("query", ["?limit=0", "?limit=101", "?offset=-1", "?status=unknown"])
def test_payment_list_rejects_invalid_query_parameters(
    api_client: TestClient, query: str
) -> None:
    response = api_client.get(
        f"/v1/payments{query}",
        headers={"X-API-Key": "local-development-key"},
    )
    assert response.status_code == 422


def test_payment_list_requires_api_key(api_client: TestClient) -> None:
    response = api_client.get("/v1/payments")
    assert response.status_code == 401


def test_payment_list_is_tenant_scoped(tmp_path: Path, monkeypatch) -> None:
    database_url = f"sqlite+aiosqlite:///{tmp_path / 'payment-list-tenants.db'}"
    monkeypatch.setenv("FRINGEPAY_DATABASE_URL", database_url)
    get_settings.cache_clear()

    async def seed() -> tuple[str, str, str]:
        database = Database(database_url)
        await database.create_schema()
        repository = PaymentRepository(database)
        tenant_id, tenant_key = await repository.create_tenant("List Isolation Tenant")
        tenant_payment, _ = await repository.reserve(
            CreatePayment(Money(1200, "KES"), "tenant-only-order"),
            "tenant-only-idempotency",
            tenant_id=tenant_id,
        )
        await repository.reserve(
            CreatePayment(Money(1300, "KES"), "local-only-order"),
            "local-only-idempotency",
            tenant_id="local",
        )
        await database.close()
        return tenant_id, tenant_key, tenant_payment.id

    try:
        _, tenant_key, tenant_payment_id = asyncio.run(seed())
        with TestClient(app) as client:
            local_list = client.get(
                "/v1/payments", headers={"X-API-Key": "local-development-key"}
            )
            tenant_list = client.get(
                "/v1/payments", headers={"X-API-Key": tenant_key}
            )

        assert local_list.status_code == 200
        assert local_list.json()["total"] == 1
        assert all(item["id"] != tenant_payment_id for item in local_list.json()["items"])
        assert tenant_list.status_code == 200
        assert tenant_list.json()["total"] == 1
        assert tenant_list.json()["items"][0]["id"] == tenant_payment_id
    finally:
        get_settings.cache_clear()
