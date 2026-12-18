"""Tenant-scoped payment listing queries."""

from __future__ import annotations

from sqlalchemy import func, select

from fringepay.domain import Money, Payment, PaymentStatus
from fringepay.persistence import PaymentRepository, PaymentRow


async def list_tenant_payments(
    repository: PaymentRepository,
    tenant_id: str,
    *,
    limit: int,
    offset: int,
    payment_status: PaymentStatus | None = None,
) -> tuple[list[Payment], int]:
    """Return one tenant's payments in stable newest-first order and total count.

    Phone numbers are intentionally omitted from list projections; this avoids
    decrypting customer PII for an endpoint that never returns it.
    """
    filters = [PaymentRow.tenant_id == tenant_id]
    if payment_status is not None:
        filters.append(PaymentRow.status == payment_status.value)

    statement = (
        select(PaymentRow)
        .where(*filters)
        .order_by(PaymentRow.created_at.desc(), PaymentRow.id.desc())
        .offset(offset)
        .limit(limit)
    )
    count_statement = select(func.count()).select_from(PaymentRow).where(*filters)

    async with repository.database.sessions() as session:
        rows = (await session.scalars(statement)).all()
        total = await session.scalar(count_statement)

    payments = [
        Payment(
            id=row.id,
            amount=Money(row.amount_minor, row.currency),
            reference=row.reference,
            provider=row.provider,
            provider_reference=row.provider_reference,
            status=PaymentStatus(row.status),
        )
        for row in rows
    ]
    return payments, int(total or 0)
