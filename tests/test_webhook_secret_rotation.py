"""Tests for merchant webhook signing-secret rotation."""

from pathlib import Path

from cryptography.fernet import Fernet
from fastapi.testclient import TestClient

from fringepay.config import get_settings
from fringepay.main import app


def test_secret_rotation_is_one_time_and_has_overlap(
    tmp_path: Path, monkeypatch
) -> None:
    database_url = f"sqlite+aiosqlite:///{tmp_path / 'webhook-rotation.db'}"
    monkeypatch.setenv("FRINGEPAY_DATABASE_URL", database_url)
    monkeypatch.setenv(
        "FRINGEPAY_WEBHOOK_SECRET_ENCRYPTION_KEY",
        Fernet.generate_key().decode("ascii"),
    )
    get_settings.cache_clear()

    async def allow_test_destination(url: str) -> None:
        assert url == "https://merchant.example/rotate"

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
                json={"url": "https://merchant.example/rotate"},
            )
            assert created.status_code == 201
            endpoint_id = created.json()["id"]
            original_secret = created.json()["secret"]

            rotated = client.post(
                f"/v1/webhook-endpoints/{endpoint_id}/rotate-secret",
                headers=headers,
            )
            assert rotated.status_code == 200
            result = rotated.json()
            assert result["secret"].startswith("fpwhsec_")
            assert result["secret"] != original_secret
            assert result["grace_period_seconds"] == 86400
            assert result["previous_secret_valid_until"] > result["rotated_at"]

            listed = client.get("/v1/webhook-endpoints", headers=headers)
            assert "secret" not in listed.json()["items"][0]

            missing = client.post(
                "/v1/webhook-endpoints/not-this-tenant/rotate-secret",
                headers=headers,
            )
            assert missing.status_code == 404

            assert client.delete(
                f"/v1/webhook-endpoints/{endpoint_id}",
                headers=headers,
            ).status_code == 204
            rejected = client.post(
                f"/v1/webhook-endpoints/{endpoint_id}/rotate-secret",
                headers=headers,
            )
            assert rejected.status_code == 409
    finally:
        get_settings.cache_clear()
