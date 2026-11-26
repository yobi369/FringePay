from pathlib import Path

import pytest

from fringepay.persistence import Database, PaymentRepository, TenantRow


@pytest.mark.asyncio
async def test_existing_tenant_can_rotate_api_key_without_downtime(
    tmp_path: Path,
) -> None:
    database = Database(f"sqlite+aiosqlite:///{tmp_path / 'api-key-rotation.db'}")
    await database.create_schema()
    repository = PaymentRepository(database)
    tenant_id, original_key = await repository.create_tenant("Rotation Tenant")

    replacement_key = await repository.create_api_key(
        tenant_id, "scheduled-rotation"
    )
    assert replacement_key != original_key
    assert await repository.authenticate_api_key(original_key) == tenant_id
    assert await repository.authenticate_api_key(replacement_key) == tenant_id

    revoked = await repository.revoke_api_key(tenant_id, original_key[:24])
    assert revoked is True
    assert await repository.authenticate_api_key(original_key) is None
    assert await repository.authenticate_api_key(replacement_key) == tenant_id

    revoked_replacement = await repository.revoke_api_key(
        tenant_id, replacement_key[:24]
    )
    assert revoked_replacement is True
    assert await repository.authenticate_api_key(replacement_key) is None
    await database.close()


@pytest.mark.asyncio
async def test_api_key_issue_rejects_invalid_labels_missing_or_inactive_tenants(
    tmp_path: Path,
) -> None:
    database = Database(f"sqlite+aiosqlite:///{tmp_path / 'api-key-issue.db'}")
    await database.create_schema()
    repository = PaymentRepository(database)
    tenant_id, _ = await repository.create_tenant("Inactive Rotation Tenant")

    with pytest.raises(ValueError, match="label must contain"):
        await repository.create_api_key(tenant_id, " ")

    with pytest.raises(KeyError, match="tenant not found"):
        await repository.create_api_key("missing-tenant", "replacement")

    async with database.sessions() as session:
        async with session.begin():
            tenant = await session.get(TenantRow, tenant_id)
            assert tenant is not None
            tenant.status = "suspended"

    with pytest.raises(ValueError, match="inactive tenant"):
        await repository.create_api_key(tenant_id, "blocked-replacement")
    await database.close()
