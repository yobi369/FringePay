"""PostgreSQL transaction atomicity tests for payment reservations and dispatch."""

import os
from uuid import uuid4

import pytest
from sqlalchemy import event, func, select
from sqlalchemy.orm import Session

from fringepay.domain import Money, PaymentStatus
from fringepay.persistence import (
    Database,
    IdempotencyRow,
    PaymentRepository,
    PaymentRow,
    ProviderDispatchOutboxRow,
)
from fringepay.service import CreatePayment


def postgres_url() -> str:
    url = os.getenv("FRINGEPAY_TEST_DATABASE_URL")
    if not url:
        pytest.skip("PostgreSQL integration URL is not configured")
    return url


@pytest.mark.asyncio
async def test_postgres_reservation_rolls_back_all_records_when_outbox_insert_fails() -> None:
    database = Database(postgres_url())
    await database.create_schema()
    repository = PaymentRepository(database)
    suffix = uuid4().hex
    idempotency_key = f"rollback-reserve-{suffix}"
    reference = f"rollback-reserve-{suffix}"

    def fail_when_outbox_is_added(session, flush_context, instances) -> None:
        if any(isinstance(row, ProviderDispatchOutboxRow) for row in session.new):
            raise RuntimeError("simulated outbox persistence failure")

    event.listen(Session, "before_flush", fail_when_outbox_is_added)
    try:
        with pytest.raises(RuntimeError, match="simulated outbox persistence failure"):
            await repository.reserve(
                CreatePayment(Money(1250, "KES"), reference),
                idempotency_key,
            )
    finally:
        event.remove(Session, "before_flush", fail_when_outbox_is_added)

    async with database.sessions() as session:
        payment_count = await session.scalar(
            select(func.count()).select_from(PaymentRow).where(
                PaymentRow.reference == reference
            )
        )
        idempotency_count = await session.scalar(
            select(func.count()).select_from(IdempotencyRow).where(
                IdempotencyRow.key == idempotency_key
            )
        )
        outbox_count = await session.scalar(
            select(func.count())
            .select_from(ProviderDispatchOutboxRow)
            .join(PaymentRow, ProviderDispatchOutboxRow.payment_id == PaymentRow.id)
            .where(PaymentRow.reference == reference)
        )

    assert payment_count == 0
    assert idempotency_count == 0
    assert outbox_count == 0
    await database.close()


@pytest.mark.asyncio
async def test_postgres_dispatch_completion_rolls_back_payment_and_outbox_together() -> None:
    database = Database(postgres_url())
    await database.create_schema()
    repository = PaymentRepository(database)
    suffix = uuid4().hex
    payment, created = await repository.reserve(
        CreatePayment(Money(2400, "KES"), f"rollback-dispatch-{suffix}"),
        f"rollback-dispatch-{suffix}",
    )
    assert created is True
    claim = await repository.claim_dispatch(payment.id)
    assert claim is not None
    outbox_id, _ = claim

    def fail_after_payment_update(mapper, connection, target) -> None:
        raise RuntimeError("simulated failure after payment update")

    event.listen(PaymentRow, "after_update", fail_after_payment_update)
    try:
        with pytest.raises(RuntimeError, match="simulated failure after payment update"):
            await repository.complete_dispatch(
                outbox_id, PaymentStatus.SUCCEEDED, "provider-ref-rollback"
            )
    finally:
        event.remove(PaymentRow, "after_update", fail_after_payment_update)

    persisted_payment = await repository.get(payment.id)
    persisted_outbox = await repository.outbox_status(outbox_id)

    assert persisted_payment is not None
    assert persisted_payment.status is PaymentStatus.PENDING
    assert persisted_payment.provider_reference is None
    assert persisted_outbox == ("processing", 1, None)
    await database.close()
