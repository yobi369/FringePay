"""Tenant-scoped merchant webhook delivery inspection and replay API."""

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status

from fringepay.api import require_api_key
from fringepay.persistence import PaymentRepository

router = APIRouter(
    prefix="/webhook-deliveries",
    tags=["merchant webhooks"],
    dependencies=[Depends(require_api_key)],
)

ALLOWED_STATUSES = {
    "pending", "processing", "retry", "delivered", "dead_letter", "cancelled"
}


@router.get("")
async def list_webhook_deliveries(
    request: Request,
    endpoint_id: str | None = None,
    delivery_status: str | None = Query(default=None, alias="status"),
    limit: int = Query(default=50, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
) -> dict[str, object]:
    """List delivery outcomes for the authenticated tenant."""
    if delivery_status is not None and delivery_status not in ALLOWED_STATUSES:
        raise HTTPException(status_code=422, detail="unsupported delivery status")
    repository: PaymentRepository = request.app.state.repository
    return await repository.list_webhook_deliveries(
        request.state.tenant_id,
        endpoint_id=endpoint_id,
        delivery_status=delivery_status,
        limit=limit,
        offset=offset,
    )


@router.get("/{delivery_id}")
async def get_webhook_delivery(delivery_id: str, request: Request) -> dict[str, object]:
    """Inspect one tenant-owned delivery, including its event payload and latest outcome."""
    repository: PaymentRepository = request.app.state.repository
    delivery = await repository.get_webhook_delivery(
        request.state.tenant_id, delivery_id
    )
    if delivery is None:
        raise HTTPException(status_code=404, detail="webhook delivery not found")
    return delivery


@router.post("/{delivery_id}/replay", status_code=status.HTTP_202_ACCEPTED)
async def replay_webhook_delivery(delivery_id: str, request: Request) -> dict[str, str]:
    """Replay a dead-letter delivery only while its endpoint remains enabled."""
    repository: PaymentRepository = request.app.state.repository
    replayed = await repository.replay_webhook_delivery(
        request.state.tenant_id, delivery_id
    )
    if not replayed:
        raise HTTPException(
            status_code=409,
            detail="delivery is not replayable or its endpoint is disabled",
        )
    return {"id": delivery_id, "status": "pending"}
