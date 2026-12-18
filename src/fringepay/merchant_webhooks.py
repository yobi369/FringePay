"""Merchant-managed outbound webhook endpoint API."""

from fastapi import APIRouter, Depends, Header, HTTPException, Request, status
from pydantic import BaseModel, Field

from fringepay.api import require_api_key
from fringepay.persistence import PaymentRepository
from fringepay.webhooks import validate_webhook_url

router = APIRouter(
    prefix="/webhook-endpoints",
    tags=["merchant webhooks"],
    dependencies=[Depends(require_api_key)],
)


class CreateWebhookEndpointBody(BaseModel):
    url: str = Field(min_length=1, max_length=2048)


class WebhookEndpointResponse(BaseModel):
    id: str
    url: str
    enabled: bool
    created_at: str
    secret: str | None = None


@router.post("", response_model=WebhookEndpointResponse, status_code=status.HTTP_201_CREATED)
async def create_webhook_endpoint(
    body: CreateWebhookEndpointBody, request: Request
) -> WebhookEndpointResponse:
    """Register an HTTPS endpoint; the signing secret is returned only once."""
    try:
        await validate_webhook_url(body.url)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    repository: PaymentRepository = request.app.state.repository
    try:
        endpoint = await repository.create_webhook_endpoint(
            request.state.tenant_id, body.url
        )
    except ValueError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    return WebhookEndpointResponse(
        id=str(endpoint["id"]),
        url=str(endpoint["url"]),
        enabled=bool(endpoint["enabled"]),
        created_at=endpoint["created_at"].isoformat(),
        secret=str(endpoint["secret"]),
    )


@router.get("")
async def list_webhook_endpoints(request: Request) -> dict[str, object]:
    """List this tenant's endpoints without exposing signing secrets."""
    repository: PaymentRepository = request.app.state.repository
    endpoints = await repository.list_webhook_endpoints(request.state.tenant_id)
    return {
        "items": [
            {
                **endpoint,
                "created_at": endpoint["created_at"].isoformat(),
                "disabled_at": (
                    endpoint["disabled_at"].isoformat()
                    if endpoint["disabled_at"] is not None else None
                ),
            }
            for endpoint in endpoints
        ]
    }


@router.delete("/{endpoint_id}", status_code=status.HTTP_204_NO_CONTENT)
async def disable_webhook_endpoint(endpoint_id: str, request: Request) -> None:
    """Disable a tenant-owned endpoint without deleting its delivery history."""
    repository: PaymentRepository = request.app.state.repository
    disabled = await repository.disable_webhook_endpoint(
        request.state.tenant_id, endpoint_id
    )
    if not disabled:
        raise HTTPException(status_code=404, detail="webhook endpoint not found")
