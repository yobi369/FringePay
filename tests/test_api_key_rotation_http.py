from pathlib import Path

from fastapi.testclient import TestClient

from fringepay.config import get_settings
from fringepay.main import app


def test_api_key_rotation_revokes_old_key_and_returns_replacement_once(
    tmp_path: Path, monkeypatch
) -> None:
    database_path = tmp_path / "api-key-rotation-http.db"
    monkeypatch.setenv(
        "FRINGEPAY_DATABASE_URL", f"sqlite+aiosqlite:///{database_path}"
    )
    get_settings.cache_clear()
    try:
        with TestClient(app) as client:
            rotated = client.post(
                "/v1/api-keys/rotate",
                headers={"X-API-Key": "local-development-key"},
                json={"label": "scheduled-rotation"},
            )

            assert rotated.status_code == 200
            body = rotated.json()
            replacement = body["api_key"]
            assert body["rotated"] is True
            assert replacement.startswith("fp_test_")
            assert body["key_prefix"] == replacement[:24]
            assert "shown again" in body["message"]

            old_key_response = client.get(
                "/v1/payments",
                headers={"X-API-Key": "local-development-key"},
            )
            new_key_response = client.get(
                "/v1/payments",
                headers={"X-API-Key": replacement},
            )

            assert old_key_response.status_code == 401
            assert new_key_response.status_code == 200
            assert new_key_response.json()["items"] == []
    finally:
        get_settings.cache_clear()


def test_api_key_rotation_requires_authentication(tmp_path: Path, monkeypatch) -> None:
    database_path = tmp_path / "api-key-rotation-auth.db"
    monkeypatch.setenv(
        "FRINGEPAY_DATABASE_URL", f"sqlite+aiosqlite:///{database_path}"
    )
    get_settings.cache_clear()
    try:
        with TestClient(app) as client:
            response = client.post(
                "/v1/api-keys/rotate",
                json={"label": "unauthorized-rotation"},
            )
        assert response.status_code == 401
    finally:
        get_settings.cache_clear()


def test_api_key_rotation_rejects_blank_label(tmp_path: Path, monkeypatch) -> None:
    database_path = tmp_path / "api-key-rotation-label.db"
    monkeypatch.setenv(
        "FRINGEPAY_DATABASE_URL", f"sqlite+aiosqlite:///{database_path}"
    )
    get_settings.cache_clear()
    try:
        with TestClient(app) as client:
            response = client.post(
                "/v1/api-keys/rotate",
                headers={"X-API-Key": "local-development-key"},
                json={"label": "   "},
            )
        assert response.status_code == 409
        assert "label" in response.json()["detail"]
    finally:
        get_settings.cache_clear()
