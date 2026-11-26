from pathlib import Path

import pytest

from fringepay.persistence import Database, PaymentRepository


@pytest.mark.asyncio
async def test_tenant_suspension_blocks_keys_and_records_audit_history(
    tmp_path: Path,
) -> None:
    database = Database(f"sqlite+aiosqlite:///{tmp_path / 'tenant-suspension.db'}")
    await database.create_schema()
    repository = PaymentRepository(database)
    tenant_id, original_key = await repository.create_tenant("Suspension Tenant")
    replacement_key = await repository.create_api_key(tenant_id, "rotation-before-suspend")

    assert await repository.authenticate_api_key(original_key) == tenant_id
    assert await repository.authenticate_api_key(replacement_key) == tenant_id

    suspended = await repository.set_tenant_status(
        tenant_id,
        "suspended",
        "ops@example.test",
        "Temporary suspension pending merchant review",
    )
    assert suspended is True
    assert await repository.authenticate_api_key(original_key) is None
    assert await repository.authenticate_api_key(replacement_key) is None

    with pytest.raises(ValueError, match="inactive tenant"):
        await repository.create_api_key(tenant_id, "blocked-during-suspension")

    suspended_snapshot = await repository.tenant_status_snapshot(tenant_id)
    assert suspended_snapshot["status"] == "suspended"
    history = suspended_snapshot["history"]
    assert len(history) == 1
    assert history[0]["previous_status"] == "active"
    assert history[0]["new_status"] == "suspended"
    assert history[0]["actor"] == "ops@example.test"
    assert history[0]["reason"] == "Temporary suspension pending merchant review"

    unchanged = await repository.set_tenant_status(
        tenant_id, "suspended", "ops@example.test", "Duplicate request"
    )
    assert unchanged is False
    assert len((await repository.tenant_status_snapshot(tenant_id))["history"]) == 1

    activated = await repository.set_tenant_status(
        tenant_id,
        "active",
        "ops@example.test",
        "Merchant review completed",
    )
    assert activated is True
    assert await repository.authenticate_api_key(original_key) == tenant_id
    assert await repository.authenticate_api_key(replacement_key) == tenant_id

    active_snapshot = await repository.tenant_status_snapshot(tenant_id)
    assert active_snapshot["status"] == "active"
    assert len(active_snapshot["history"]) == 2
    assert active_snapshot["history"][0]["new_status"] == "active"
    assert active_snapshot["history"][1]["new_status"] == "suspended"
    await database.close()


@pytest.mark.asyncio
async def test_tenant_status_audit_rejects_invalid_changes(
    tmp_path: Path,
) -> None:
    database = Database(f"sqlite+aiosqlite:///{tmp_path / 'tenant-status-invalid.db'}")
    await database.create_schema()
    repository = PaymentRepository(database)
    tenant_id, _ = await repository.create_tenant("Status Validation Tenant")

    with pytest.raises(ValueError, match="active or suspended"):
        await repository.set_tenant_status(
            tenant_id, "deleted", "operator", "invalid transition"
        )
    with pytest.raises(ValueError, match="audit actor"):
        await repository.set_tenant_status(tenant_id, "suspended", " ", "valid reason")
    with pytest.raises(ValueError, match="audit reason"):
        await repository.set_tenant_status(tenant_id, "suspended", "operator", " ")
    with pytest.raises(KeyError, match="tenant not found"):
        await repository.set_tenant_status(
            "missing-tenant", "suspended", "operator", "unknown tenant"
        )
    await database.close()
