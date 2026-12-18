import asyncio
import os
from uuid import uuid4

import pytest

from fringepay.domain import Money
from fringepay.persistence import Database, PaymentRepository
from fringepay.service import CreatePayment


@pytest.mark.asyncio
async def test_postgres_concurrent_idempotency_and_outbox_claims() -> None:
    database_url = os.getenv("FRINGEPAY_TEST_DATABASE_URL")
    if not database_url:
        pytest.skip("PostgreSQL concurrency URL is not configured")

    database = Database(database_url)
    await database.create_schema()
    repository = PaymentRepository(database)
    request = CreatePayment(Money(4200, "KES"), f"concurrent-{uuid4()}")
    key = f"concurrent-key-{uuid4()}"

    reservations = await asyncio.gather(
        repository.reserve(request, key),
        repository.reserve(request, key),
    )
    payment_ids = {payment.id for payment, _ in reservations}
    created_count = sum(created for _, created in reservations)
    assert len(payment_ids) == 1
    assert created_count == 1

    payment_id = next(iter(payment_ids))
    claims = await asyncio.gather(
        repository.claim_dispatch(payment_id),
        repository.claim_dispatch(payment_id),
    )
    assert sum(claim is not None for claim in claims) == 1
    await database.close()


@pytest.mark.asyncio
async def test_postgres_many_concurrent_retries_create_exactly_one_payment() -> None:
    """A burst of identical retries must share one durable reservation."""
    database_url = os.getenv("FRINGEPAY_TEST_DATABASE_URL")
    if not database_url:
        pytest.skip("PostgreSQL concurrency URL is not configured")

    database = Database(database_url)
    try:
        await database.create_schema()
        repository = PaymentRepository(database)
        request = CreatePayment(Money(7350, "KES"), f"burst-{uuid4()}")
        key = f"burst-key-{uuid4()}"

        reservations = await asyncio.gather(
            *(repository.reserve(request, key) for _ in range(16))
        )

        payment_ids = {payment.id for payment, _ in reservations}
        assert len(payment_ids) == 1
        assert sum(created for _, created in reservations) == 1
        assert sum(not created for _, created in reservations) == 15
    finally:
        await database.close()


@pytest.mark.asyncio
async def test_postgres_idempotency_keys_are_isolated_between_tenants() -> None:
    """The same merchant key is independent in separate tenant namespaces."""
    database_url = os.getenv("FRINGEPAY_TEST_DATABASE_URL")
    if not database_url:
        pytest.skip("PostgreSQL concurrency URL is not configured")

    database = Database(database_url)
    try:
        await database.create_schema()
        repository = PaymentRepository(database)
        tenant_a, _ = await repository.create_tenant(f"Concurrency A {uuid4()}")
        tenant_b, _ = await repository.create_tenant(f"Concurrency B {uuid4()}")
        key = f"shared-key-{uuid4()}"
        request = CreatePayment(Money(1200, "KES"), f"tenant-isolation-{uuid4()}")

        reservations = await asyncio.gather(
            repository.reserve(request, key, tenant_id=tenant_a),
            repository.reserve(request, key, tenant_id=tenant_b),
        )

        assert reservations[0][0].id != reservations[1][0].id
        assert reservations[0][1] is True
        assert reservations[1][1] is True
        assert await repository.get(reservations[0][0].id, tenant_a) is not None
        assert await repository.get(reservations[0][0].id, tenant_b) is None
        assert await repository.get(reservations[1][0].id, tenant_b) is not None
        assert await repository.get(reservations[1][0].id, tenant_a) is None
    finally:
        await database.close()


@pytest.mark.asyncio
async def test_postgres_concurrent_reuse_with_different_payloads_has_one_winner() -> None:
    """Racing payloads cannot both claim the same tenant idempotency key."""
    from fringepay.persistence import PersistentIdempotencyConflict

    database_url = os.getenv("FRINGEPAY_TEST_DATABASE_URL")
    if not database_url:
        pytest.skip("PostgreSQL concurrency URL is not configured")

    database = Database(database_url)
    try:
        await database.create_schema()
        repository = PaymentRepository(database)
        key = f"conflicting-key-{uuid4()}"
        reference = f"conflicting-request-{uuid4()}"
        requests = [
            CreatePayment(Money(amount, "KES"), reference)
            for amount in (2100, 2200, 2300, 2400)
        ]

        outcomes = await asyncio.gather(
            *(repository.reserve(request, key) for request in requests),
            return_exceptions=True,
        )

        successes = [item for item in outcomes if not isinstance(item, Exception)]
        conflicts = [
            item for item in outcomes
            if isinstance(item, PersistentIdempotencyConflict)
        ]
        unexpected = [
            item for item in outcomes
            if isinstance(item, Exception)
            and not isinstance(item, PersistentIdempotencyConflict)
        ]
        assert len(successes) == 1
        assert successes[0][1] is True
        assert len(conflicts) == 3
        assert unexpected == []
    finally:
        await database.close()

