from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from fringepay.config import Settings, get_settings
from fringepay.main import app
from fringepay.persistence import Database, PaymentRepository


@pytest.mark.asyncio
async def test_api_key_listing_revocation_and_audit_are_tenant_scoped(
    tmp_path: Path,
) -> None:
    database = Database(f"sqlite+aiosqlite:///{tmp_path / 'api-key-management.db'}")
    await database.create_schema()
    repository = PaymentRepository(database)
    tenant_id, current_key = await repository.create_tenant("Credential Owner")
    other_tenant_id, foreign_key = await repository.create_tenant("Other Tenant")
    target_key = await repository.create_api_key(tenant_id, "old-integration")
    foreign_target = await repository.create_api_key(other_tenant_id, "foreign-key")

    keys = await repository.list_api_keys(tenant_id, current_key)
    current = next(item for item in keys if item["is_current"])
    target = next(item for item in keys if item["key_prefix"] == target_key[:24])
    assert current["key_prefix"] == current_key[:24]
    assert "key_hash" not in current
    assert "api_key" not in current

    with pytest.raises(ValueError, match="cannot revoke the credential used"):
        await repository.revoke_api_key_by_id(
            tenant_id, current["id"], current_key, "operator:test", "self revoke"
        )

    assert await repository.revoke_api_key_by_id(
        tenant_id, target["id"], current_key, "api_key:" + current_key[:24],
        "integration retired",
    )
    assert await repository.authenticate_api_key(target_key) is None
    assert await repository.authenticate_api_key(current_key) == tenant_id

    # A credential belonging to another tenant is invisible to this tenant.
    assert not await repository.revoke_api_key_by_id(
        tenant_id, next(
            item["id"] for item in await repository.list_api_keys(
                other_tenant_id, foreign_key
            ) if item["key_prefix"] == foreign_target[:24]
        ), current_key, "operator:test", "cross-tenant attempt"
    )

    history = await repository.api_key_audit_history(tenant_id)
    assert len(history) == 1
    assert history[0]["action"] == "revoked"
    assert history[0]["reason"] == "integration retired"
    assert history[0]["actor"] == "api_key:" + current_key[:24]

    replacement = await repository.rotate_api_key(
        tenant_id, current_key, "rotated-current"
    )
    history = await repository.api_key_audit_history(tenant_id)
    assert [event["action"] for event in history] == ["rotated", "revoked"]
    assert await repository.authenticate_api_key(current_key) is None
    assert await repository.authenticate_api_key(replacement) == tenant_id
    await database.close()


def test_api_key_management_routes_return_safe_metadata_and_require_auth(
    tmp_path: Path, monkeypatch
) -> None:
    database_path = tmp_path / "api-key-management-http.db"
    monkeypatch.setenv(
        "FRINGEPAY_DATABASE_URL", f"sqlite+aiosqlite:///{database_path}"
    )
    get_settings.cache_clear()
    try:
        with TestClient(app) as client:
            unauthenticated = client.get("/v1/api-keys")
            assert unauthenticated.status_code == 401

            headers = {"X-API-Key": "local-development-key"}
            listed = client.get("/v1/api-keys", headers=headers)
            assert listed.status_code == 200
            body = listed.json()
            assert body["count"] == 1
            credential = body["items"][0]
            assert credential["is_current"] is True
            assert "key_hash" not in credential
            assert "api_key" not in credential

            audit = client.get("/v1/api-keys/audit", headers=headers)
            assert audit.status_code == 200
            assert audit.json()["items"] == []

            self_revoke = client.post(
                f"/v1/api-keys/{credential['id']}/revoke",
                headers=headers,
                json={"reason": "testing"},
            )
            assert self_revoke.status_code == 409
    finally:
        get_settings.cache_clear()


def test_operator_key_issuance_requires_separate_token_and_audits(
    tmp_path: Path, monkeypatch
) -> None:
    database_path = tmp_path / "operator-key-issuance.db"
    monkeypatch.setenv(
        "FRINGEPAY_DATABASE_URL", f"sqlite+aiosqlite:///{database_path}"
    )
    monkeypatch.setenv(
        "FRINGEPAY_OPERATOR_API_TOKEN", "operator-test-secret-that-is-at-least-32-chars"
    )
    get_settings.cache_clear()
    try:
        with TestClient(app) as client:
            payload = {"label": "finance-service", "reason": "Provisioning approved integration"}
            url = "/v1/operator/tenants/local/api-keys"
            missing = client.post(url, json=payload)
            assert missing.status_code == 401
            wrong = client.post(
                url, headers={"X-Operator-Token": "merchant-key"}, json=payload
            )
            assert wrong.status_code == 401
            issued = client.post(
                url, headers={"X-Operator-Token": "operator-test-secret-that-is-at-least-32-chars"},
                json=payload,
            )
            assert issued.status_code == 201
            body = issued.json()
            assert body["issued"] is True
            assert body["api_key"].startswith("fp_test_")
            assert len(body["api_key"]) > 32

            audit = client.get(
                "/v1/api-keys/audit",
                headers={"X-API-Key": "local-development-key"},
            )
            assert audit.status_code == 200
            assert len(audit.json()["items"]) == 1
            event = audit.json()["items"][0]
            assert event["action"] == "issued"
            assert event["actor"] == "operator-token"
            assert event["reason"] == payload["reason"]
    finally:
        get_settings.cache_clear()


def test_operator_can_revoke_tenant_key_with_audited_reason(
    tmp_path: Path, monkeypatch
) -> None:
    database_path = tmp_path / "operator-key-revocation.db"
    monkeypatch.setenv(
        "FRINGEPAY_DATABASE_URL", f"sqlite+aiosqlite:///{database_path}"
    )
    monkeypatch.setenv(
        "FRINGEPAY_OPERATOR_API_TOKEN", "operator-test-secret-that-is-at-least-32-chars"
    )
    get_settings.cache_clear()
    try:
        with TestClient(app) as client:
            operator_headers = {
                "X-Operator-Token": "operator-test-secret-that-is-at-least-32-chars"
            }
            issued = client.post(
                "/v1/operator/tenants/local/api-keys",
                headers=operator_headers,
                json={"label": "temporary-integration", "reason": "Create test key"},
            )
            assert issued.status_code == 201
            credential_id = next(
                item["id"]
                for item in client.get(
                    "/v1/api-keys",
                    headers={"X-API-Key": "local-development-key"},
                ).json()["items"]
                if item["key_prefix"] == issued.json()["key_prefix"]
            )
            revoke_url = f"/v1/operator/tenants/local/api-keys/{credential_id}/revoke"
            payload = {"reason": "Integration access formally retired"}
            denied = client.post(
                revoke_url,
                headers={"X-Operator-Token": "merchant-key"},
                json=payload,
            )
            assert denied.status_code == 401
            revoked = client.post(
                revoke_url, headers=operator_headers, json=payload
            )
            assert revoked.status_code == 200
            assert revoked.json()["revoked"] is True
            history = client.get(
                "/v1/api-keys/audit",
                headers={"X-API-Key": "local-development-key"},
            )
            assert history.status_code == 200
            event = next(
                item for item in history.json()["items"]
                if item["credential_id"] == credential_id
            )
            assert event["action"] == "revoked"
            assert event["actor"] == "operator-token"
            assert event["reason"] == payload["reason"]
    finally:
        get_settings.cache_clear()



def test_operator_inventory_and_audit_are_operator_only_and_tenant_scoped(
    tmp_path: Path, monkeypatch
) -> None:
    database_path = tmp_path / "operator-key-inventory.db"
    monkeypatch.setenv(
        "FRINGEPAY_DATABASE_URL", f"sqlite+aiosqlite:///{database_path}"
    )
    monkeypatch.setenv(
        "FRINGEPAY_OPERATOR_API_TOKEN", "operator-test-secret-that-is-at-least-32-chars"
    )
    get_settings.cache_clear()
    try:
        with TestClient(app) as client:
            operator_headers = {
                "X-Operator-Token": "operator-test-secret-that-is-at-least-32-chars"
            }
            issued = client.post(
                "/v1/operator/tenants/local/api-keys",
                headers=operator_headers,
                json={"label": "inventory-test", "reason": "Provision inventory test"},
            )
            assert issued.status_code == 201

            keys_url = "/v1/operator/tenants/local/api-keys"
            audit_url = "/v1/operator/tenants/local/api-keys/audit"
            denied = client.get(keys_url)
            assert denied.status_code == 401
            denied_audit = client.get(audit_url, headers={"X-Operator-Token": "wrong"})
            assert denied_audit.status_code == 401

            listed = client.get(keys_url, headers=operator_headers)
            assert listed.status_code == 200
            assert listed.json()["count"] == 2
            item = next(
                value for value in listed.json()["items"]
                if value["key_prefix"] == issued.json()["key_prefix"]
            )
            assert item["is_current"] is None
            assert "key_hash" not in item
            assert "api_key" not in item

            history = client.get(audit_url, headers=operator_headers)
            assert history.status_code == 200
            assert history.json()["count"] == 1
            assert history.json()["items"][0]["action"] == "issued"

            missing = client.get(
                "/v1/operator/tenants/not-a-tenant/api-keys",
                headers=operator_headers,
            )
            assert missing.status_code == 404
    finally:
        get_settings.cache_clear()



def test_named_operator_tokens_record_authenticated_identity(
    tmp_path: Path, monkeypatch
) -> None:
    database_path = tmp_path / "named-operator-tokens.db"
    monkeypatch.setenv(
        "FRINGEPAY_DATABASE_URL", f"sqlite+aiosqlite:///{database_path}"
    )
    monkeypatch.delenv("FRINGEPAY_OPERATOR_API_TOKEN", raising=False)
    monkeypatch.setenv(
        "FRINGEPAY_OPERATOR_API_TOKENS",
        """{
            "alice": "alice-operator-secret-that-is-at-least-32-chars",
            "bob": "bob-operator-secret-that-is-at-least-32-chars"
        }""",
    )
    get_settings.cache_clear()
    try:
        with TestClient(app) as client:
            headers = {
                "X-Operator-Token": "alice-operator-secret-that-is-at-least-32-chars"
            }
            issued = client.post(
                "/v1/operator/tenants/local/api-keys",
                headers=headers,
                json={"label": "named-operator-test", "reason": "Identity audit test"},
            )
            assert issued.status_code == 201
            history = client.get(
                "/v1/api-keys/audit",
                headers={"X-API-Key": "local-development-key"},
            )
            assert history.status_code == 200
            assert history.json()["items"][0]["actor"] == "alice"

            denied = client.get(
                "/v1/operator/tenants/local/api-keys",
                headers={"X-Operator-Token": "unknown-operator-token"},
            )
            assert denied.status_code == 401
    finally:
        get_settings.cache_clear()


def test_operator_token_map_rejects_weak_or_duplicate_tokens() -> None:
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        Settings(operator_api_tokens={"alice": "too-short"})
    with pytest.raises(ValidationError):
        Settings(
            operator_api_tokens={
                "alice": "same-operator-secret-that-is-at-least-32-chars",
                "bob": "same-operator-secret-that-is-at-least-32-chars",
            }
        )


def test_merchant_api_cannot_list_or_revoke_another_tenants_credentials(
    tmp_path: Path, monkeypatch
) -> None:
    import asyncio

    database_url = f"sqlite+aiosqlite:///{tmp_path / 'cross-tenant-credentials.db'}"
    monkeypatch.setenv("FRINGEPAY_DATABASE_URL", database_url)
    get_settings.cache_clear()

    async def seed() -> tuple[str, str, str, str, str]:
        database = Database(database_url)
        await database.create_schema()
        repository = PaymentRepository(database)
        owner_id, owner_key = await repository.create_tenant("Credential Owner")
        foreign_id, foreign_key = await repository.create_tenant("Foreign Tenant")
        foreign_credential = await repository.create_api_key(
            foreign_id, "foreign-integration"
        )
        foreign_metadata = await repository.list_api_keys(foreign_id, foreign_key)
        foreign_credential_id = next(
            item["id"]
            for item in foreign_metadata
            if item["key_prefix"] == foreign_credential[:24]
        )
        await database.close()
        return owner_id, owner_key, foreign_id, foreign_key, foreign_credential_id

    try:
        (
            owner_id,
            owner_key,
            foreign_id,
            foreign_key,
            foreign_credential_id,
        ) = asyncio.run(seed())

        with TestClient(app) as client:
            owner_headers = {"X-API-Key": owner_key}
            listed = client.get("/v1/api-keys", headers=owner_headers)
            assert listed.status_code == 200
            assert all(
                item["id"] != foreign_credential_id
                for item in listed.json()["items"]
            )

            attempted_revoke = client.post(
                f"/v1/api-keys/{foreign_credential_id}/revoke",
                headers=owner_headers,
                json={"reason": "cross-tenant authorization regression"},
            )
            assert attempted_revoke.status_code == 404

        async def verify_foreign_credential_unchanged() -> None:
            database = Database(database_url)
            repository = PaymentRepository(database)
            assert await repository.authenticate_api_key(foreign_key) == foreign_id
            foreign_history = await repository.api_key_audit_history(foreign_id)
            owner_history = await repository.api_key_audit_history(owner_id)
            assert foreign_history == []
            assert owner_history == []
            await database.close()

        asyncio.run(verify_foreign_credential_unchanged())
    finally:
        get_settings.cache_clear()
