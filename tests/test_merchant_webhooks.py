from __future__ import annotations

import json
import socket
from pathlib import Path

import httpx
import pytest
import pytest_asyncio
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient
from sqlalchemy import select

from fringepay.config import get_settings
from fringepay.delivery import deliver_one
from fringepay.domain import Money, PaymentStatus
from fringepay.main import app
from fringepay.persistence import (
    Database,
    MerchantWebhookAttemptRow,
    MerchantWebhookDeliveryRow,
    PaymentRepository,
)
from fringepay.providers import SandboxOutcome, SandboxProvider
from fringepay.service import CreatePayment
from fringepay.webhooks import validate_webhook_url, verify_hmac_webhook
from fringepay.worker import dispatch_one


@pytest_asyncio.fixture
async def webhook_repository(tmp_path: Path, monkeypatch):
    database_url = f"sqlite+aiosqlite:///{tmp_path / 'merchant-webhooks.db'}"
    monkeypatch.setenv("FRINGEPAY_DATABASE_URL", database_url)
    monkeypatch.setenv(
        "FRINGEPAY_WEBHOOK_SECRET_ENCRYPTION_KEY",
        Fernet.generate_key().decode("ascii"),
    )
    get_settings.cache_clear()
    database = Database(database_url)
    await database.create_schema()
    repository = PaymentRepository(database)
    yield repository
    await database.close()
    get_settings.cache_clear()


@pytest.mark.asyncio
async def test_status_transition_enqueues_tenant_scoped_delivery(
    webhook_repository: PaymentRepository,
) -> None:
    endpoint = await webhook_repository.create_webhook_endpoint(
        "local", "https://merchant.example/webhooks/fringepay"
    )
    payment, _ = await webhook_repository.reserve(
        CreatePayment(Money(2450, "KES"), "merchant-webhook-order"),
        "merchant-webhook-idempotency",
    )

    updated, created = await webhook_repository.apply_provider_webhook(
        "sandbox",
        "sandbox-status-event-1",
        "payload-hash-1",
        payment.id,
        PaymentStatus.SUCCEEDED,
    )

    assert created is True
    assert updated.status is PaymentStatus.SUCCEEDED
    claimed = await webhook_repository.claim_next_webhook_delivery()
    assert claimed is not None
    assert claimed["endpoint_id"] == endpoint["id"]
    assert claimed["secret"] == endpoint["secret"]
    payload = json.loads(str(claimed["payload"]))
    assert payload["type"] == "payment.status_changed"
    assert payload["data"]["payment_id"] == payment.id
    assert payload["data"]["previous_status"] == "pending"
    assert payload["data"]["status"] == "succeeded"


@pytest.mark.asyncio
async def test_endpoint_secret_is_not_returned_by_listing_and_disable_is_tenant_scoped(
    webhook_repository: PaymentRepository,
) -> None:
    endpoint = await webhook_repository.create_webhook_endpoint(
        "local", "https://merchant.example/events"
    )
    listed = await webhook_repository.list_webhook_endpoints("local")
    assert len(listed) == 1
    assert "secret" not in listed[0]
    assert await webhook_repository.disable_webhook_endpoint(
        "another-tenant", str(endpoint["id"])
    ) is False
    assert await webhook_repository.disable_webhook_endpoint(
        "local", str(endpoint["id"])
    ) is True
    assert (await webhook_repository.list_webhook_endpoints("local"))[0]["enabled"] is False


@pytest.mark.asyncio
async def test_delivery_signs_exact_body_and_marks_success(
    webhook_repository: PaymentRepository, monkeypatch
) -> None:
    from fringepay import delivery as delivery_module

    async def allow_test_destination(url: str) -> None:
        assert url == "https://merchant.example/events"

    monkeypatch.setattr(delivery_module, "validate_webhook_url", allow_test_destination)
    endpoint = await webhook_repository.create_webhook_endpoint(
        "local", "https://merchant.example/events"
    )
    payment, _ = await webhook_repository.reserve(
        CreatePayment(Money(1000, "KES"), "delivery-success-order"),
        "delivery-success-key",
    )
    await webhook_repository.apply_provider_webhook(
        "sandbox", "delivery-success-event", "delivery-success-hash",
        payment.id, PaymentStatus.FAILED,
    )
    received: dict[str, object] = {}

    async def handler(request: httpx.Request) -> httpx.Response:
        body = await request.aread()
        received["body"] = body
        received["headers"] = request.headers
        verify_hmac_webhook(
            str(endpoint["secret"]),
            request.headers["X-FringePay-Signature"],
            body,
        )
        return httpx.Response(204)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        assert await deliver_one(webhook_repository, client) is True

    assert received["headers"]["X-FringePay-Event"] == "payment.status_changed"
    assert received["headers"]["X-FringePay-Event-Id"]
    assert await webhook_repository.claim_next_webhook_delivery() is None


@pytest.mark.asyncio
async def test_transient_http_failure_is_scheduled_for_retry(
    webhook_repository: PaymentRepository, monkeypatch
) -> None:
    from fringepay import delivery as delivery_module

    async def allow_test_destination(url: str) -> None:
        return None

    monkeypatch.setattr(delivery_module, "validate_webhook_url", allow_test_destination)
    await webhook_repository.create_webhook_endpoint(
        "local", "https://merchant.example/events"
    )
    payment, _ = await webhook_repository.reserve(
        CreatePayment(Money(1000, "KES"), "delivery-retry-order"),
        "delivery-retry-key",
    )
    await webhook_repository.apply_provider_webhook(
        "sandbox", "delivery-retry-event", "delivery-retry-hash",
        payment.id, PaymentStatus.SUCCEEDED,
    )
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda request: httpx.Response(503))
    ) as client:
        assert await deliver_one(webhook_repository, client) is True

    async with webhook_repository.database.sessions() as session:
        row = await session.scalar(select(MerchantWebhookDeliveryRow))
        assert row is not None
        assert row.status == "retry"
        assert row.response_status == 503
        assert row.attempts == 1


@pytest.mark.asyncio
async def test_outbound_signature_is_timestamp_bound() -> None:
    from fringepay.webhooks import sign_outbound_webhook

    body = b'{"event":"payment.status_changed"}'
    header = sign_outbound_webhook("test-secret", body, timestamp=1_800_000_000)
    verify_hmac_webhook(
        "test-secret", header, body, now=1_800_000_000
    )
    with pytest.raises(ValueError):
        verify_hmac_webhook(
            "wrong-secret", header, body, now=1_800_000_000
        )


@pytest.mark.asyncio
async def test_webhook_url_validator_rejects_http_local_and_ip_literals() -> None:
    for url in (
        "http://merchant.example/events",
        "https://localhost/events",
        "https://127.0.0.1/events",
        "https://merchant.example:8443/events",
        "https://user:pass@merchant.example/events",
    ):
        with pytest.raises(ValueError):
            await validate_webhook_url(url)


@pytest.mark.asyncio
async def test_webhook_url_validator_rejects_private_dns_results(monkeypatch) -> None:
    def private_resolution(*args, **kwargs):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.0.0.12", 443))]

    monkeypatch.setattr(socket, "getaddrinfo", private_resolution)
    with pytest.raises(ValueError, match="non-public"):
        await validate_webhook_url("https://merchant.example/events")


def test_endpoint_management_api_is_tenant_authenticated_and_secret_is_one_time(
    tmp_path: Path, monkeypatch
) -> None:
    database_url = f"sqlite+aiosqlite:///{tmp_path / 'webhook-endpoint-api.db'}"
    monkeypatch.setenv("FRINGEPAY_DATABASE_URL", database_url)
    monkeypatch.setenv(
        "FRINGEPAY_WEBHOOK_SECRET_ENCRYPTION_KEY",
        Fernet.generate_key().decode("ascii"),
    )
    get_settings.cache_clear()

    async def allow_test_destination(url: str) -> None:
        assert url == "https://merchant.example/api/events"

    monkeypatch.setattr(
        "fringepay.merchant_webhooks.validate_webhook_url",
        allow_test_destination,
    )
    try:
        with TestClient(app) as client:
            headers = {"X-API-Key": "local-development-key"}
            created = client.post(
                "/v1/webhook-endpoints",
                headers=headers,
                json={"url": "https://merchant.example/api/events"},
            )
            assert created.status_code == 201
            body = created.json()
            assert body["secret"].startswith("fpwhsec_")
            endpoint_id = body["id"]

            listed = client.get("/v1/webhook-endpoints", headers=headers)
            assert listed.status_code == 200
            assert len(listed.json()["items"]) == 1
            assert "secret" not in listed.json()["items"][0]

            disabled = client.delete(
                f"/v1/webhook-endpoints/{endpoint_id}",
                headers=headers,
            )
            assert disabled.status_code == 204

            listed_after_disable = client.get(
                "/v1/webhook-endpoints", headers=headers
            )
            assert listed_after_disable.json()["items"][0]["enabled"] is False

            unauthenticated = client.get("/v1/webhook-endpoints")
            assert unauthenticated.status_code == 401
    finally:
        get_settings.cache_clear()


@pytest.mark.asyncio
async def test_provider_worker_completion_enqueues_merchant_status_event(
    webhook_repository: PaymentRepository,
) -> None:
    await webhook_repository.create_webhook_endpoint(
        "local", "https://merchant.example/worker-events"
    )
    payment, _ = await webhook_repository.reserve(
        CreatePayment(Money(1750, "KES"), "worker-webhook-order"),
        "worker-webhook-idempotency",
    )

    handled = await dispatch_one(
        webhook_repository, SandboxProvider(SandboxOutcome.SUCCEEDED)
    )

    assert handled is True
    delivery = await webhook_repository.claim_next_webhook_delivery()
    assert delivery is not None
    event = json.loads(str(delivery["payload"]))
    assert event["data"]["payment_id"] == payment.id
    assert event["data"]["previous_status"] == "pending"
    assert event["data"]["status"] == "succeeded"


@pytest.mark.asyncio
async def test_delivery_management_is_tenant_scoped_and_replay_preserves_event_id(
    webhook_repository: PaymentRepository,
) -> None:
    from fringepay.persistence import MerchantWebhookEndpointRow

    endpoint = await webhook_repository.create_webhook_endpoint(
        "local", "https://merchant.example/management-events"
    )
    payment, _ = await webhook_repository.reserve(
        CreatePayment(Money(2200, "KES"), "management-order"),
        "management-idempotency",
    )
    await webhook_repository.apply_provider_webhook(
        "sandbox", "management-event", "management-hash",
        payment.id, PaymentStatus.SUCCEEDED,
    )
    async with webhook_repository.database.sessions() as session:
        async with session.begin():
            row = await session.scalar(select(MerchantWebhookDeliveryRow))
            assert row is not None
            row.status = "dead_letter"
            row.attempts = 12
            row.last_error_code = "remote_rejected"

    listed = await webhook_repository.list_webhook_deliveries(
        "local", endpoint_id=str(endpoint["id"]), delivery_status="dead_letter"
    )
    assert listed["total"] == 1
    item = listed["items"][0]
    delivery_id = str(item["id"])
    original_event_id = str(item["event_id"])
    assert item["attempts"] == 12
    assert item["last_error_code"] == "remote_rejected"

    assert await webhook_repository.get_webhook_delivery(
        "another-tenant", delivery_id
    ) is None
    assert await webhook_repository.replay_webhook_delivery(
        "another-tenant", delivery_id
    ) is False
    assert await webhook_repository.replay_webhook_delivery(
        "local", delivery_id
    ) is True

    detail = await webhook_repository.get_webhook_delivery("local", delivery_id)
    assert detail is not None
    assert detail["status"] == "pending"
    assert detail["attempts"] == 0
    assert detail["replay_count"] == 1
    assert detail["event_id"] == original_event_id
    assert detail["payload"]["id"] == original_event_id

    assert await webhook_repository.replay_webhook_delivery(
        "local", delivery_id
    ) is False

    async with webhook_repository.database.sessions() as session:
        async with session.begin():
            endpoint_row = await session.get(MerchantWebhookEndpointRow, endpoint["id"])
            assert endpoint_row is not None
            endpoint_row.enabled = False
    async with webhook_repository.database.sessions() as session:
        async with session.begin():
            delivery = await session.get(MerchantWebhookDeliveryRow, delivery_id)
            assert delivery is not None
            delivery.status = "dead_letter"
    assert await webhook_repository.replay_webhook_delivery(
        "local", delivery_id
    ) is False


@pytest.mark.asyncio
async def test_delivery_attempt_history_records_each_result(
    webhook_repository: PaymentRepository,
) -> None:
    await webhook_repository.create_webhook_endpoint(
        "local", "https://merchant.example/attempt-history"
    )
    payment, _ = await webhook_repository.reserve(
        CreatePayment(Money(1750, "KES"), "attempt-history-order"),
        "attempt-history-idempotency",
    )
    await webhook_repository.apply_provider_webhook(
        "sandbox", "attempt-history-event", "attempt-history-hash",
        payment.id, PaymentStatus.SUCCEEDED,
    )

    first = await webhook_repository.claim_next_webhook_delivery()
    assert first is not None
    delivery_id = str(first["id"])
    await webhook_repository.retry_webhook_delivery(
        delivery_id, "http_503", 503
    )

    async with webhook_repository.database.sessions() as session:
        async with session.begin():
            row = await session.get(MerchantWebhookDeliveryRow, delivery_id)
            assert row is not None
            row.available_at = row.created_at

    second = await webhook_repository.claim_next_webhook_delivery()
    assert second is not None
    assert second["id"] == delivery_id
    await webhook_repository.complete_webhook_delivery(delivery_id, 204)

    detail = await webhook_repository.get_webhook_delivery("local", delivery_id)
    assert detail is not None
    history = detail["attempt_history"]
    assert len(history) == 2
    assert history[0]["attempt_number"] == 1
    assert history[0]["outcome"] == "retry"
    assert history[0]["response_status"] == 503
    assert history[0]["error_code"] == "http_503"
    assert history[1]["attempt_number"] == 2
    assert history[1]["outcome"] == "delivered"
    assert history[1]["response_status"] == 204
    assert history[0]["finished_at"] is not None
    assert history[1]["finished_at"] is not None

    async with webhook_repository.database.sessions() as session:
        attempts = (await session.scalars(
            select(MerchantWebhookAttemptRow).where(
                MerchantWebhookAttemptRow.delivery_id == delivery_id
            )
        )).all()
        assert len(attempts) == 2



@pytest.mark.asyncio
async def test_stale_webhook_lease_recovery_respects_attempt_limit(
    webhook_repository: PaymentRepository,
) -> None:
    from datetime import UTC, datetime, timedelta
    from uuid import uuid4

    endpoint = await webhook_repository.create_webhook_endpoint(
        "local", "https://merchant.example/lease-recovery"
    )
    payment, _ = await webhook_repository.reserve(
        CreatePayment(Money(1000, "KES"), f"lease-recovery-{uuid4()}"),
        f"lease-recovery-key-{uuid4()}",
    )
    await webhook_repository.apply_provider_webhook(
        "sandbox", f"lease-recovery-event-{uuid4()}",
        f"lease-recovery-hash-{uuid4()}", payment.id, PaymentStatus.SUCCEEDED,
    )
    old_lock = datetime.now(UTC) - timedelta(minutes=5)
    async with webhook_repository.database.sessions() as session:
        async with session.begin():
            rows = (await session.scalars(select(MerchantWebhookDeliveryRow))).all()
            assert len(rows) == 1
            row = rows[0]
            row.status = "processing"
            row.attempts = 12
            row.locked_at = old_lock
            session.add(MerchantWebhookAttemptRow(
                id=str(uuid4()), tenant_id="local", delivery_id=row.id,
                attempt_number=12, outcome="processing", started_at=old_lock,
            ))

    assert await webhook_repository.recover_stale_webhook_deliveries() == 1

    async with webhook_repository.database.sessions() as session:
        row = await session.scalar(select(MerchantWebhookDeliveryRow))
        attempt = await session.scalar(select(MerchantWebhookAttemptRow))
        assert row is not None
        assert row.endpoint_id == endpoint["id"]
        assert row.status == "dead_letter"
        assert row.locked_at is None
        assert row.last_error_code == "delivery_attempt_limit"
        assert attempt is not None
        assert attempt.outcome == "dead_letter"
        assert attempt.error_code == "delivery_attempt_limit"


@pytest.mark.asyncio
async def test_stale_webhook_recovery_rejects_non_positive_lease(
    webhook_repository: PaymentRepository,
) -> None:
    with pytest.raises(ValueError, match="must be positive"):
        await webhook_repository.recover_stale_webhook_deliveries(0)
