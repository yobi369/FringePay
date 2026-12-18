"""Merchant-managed outbound webhook endpoint API."""

from datetime import UTC, datetime, timedelta
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, Field
from sqlalchemy import DateTime, ForeignKeyConstraint, Index, String, select
from sqlalchemy.orm import Mapped, mapped_column

from fringepay.api import require_api_key
from fringepay.persistence import (
    Base,
    MerchantWebhookEndpointRow,
    PaymentRepository,
)
from fringepay.webhooks import validate_webhook_url

SECRET_ROTATION_GRACE = timedelta(hours=24)

router = APIRouter(
    prefix="/webhook-endpoints",
    tags=["merchant webhooks"],
    dependencies=[Depends(require_api_key)],
)


class WebhookSecretRotationRow(Base):
    """Append-only metadata for one-time webhook signing-secret rotations."""

    __tablename__ = "merchant_webhook_secret_rotations"
    __table_args__ = (
        ForeignKeyConstraint(
            ["tenant_id", "endpoint_id"],
            ["merchant_webhook_endpoints.tenant_id", "merchant_webhook_endpoints.id"],
            ondelete="RESTRICT",
        ),
        Index(
            "ix_webhook_secret_rotations_endpoint_time",
            "tenant_id", "endpoint_id", "rotated_at",
        ),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String(36), nullable=False)
    endpoint_id: Mapped[str] = mapped_column(String(36), nullable=False)
    rotated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    previous_secret_valid_until: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )


class CreateWebhookEndpointBody(BaseModel):
    url: str = Field(min_length=1, max_length=2048)


class WebhookEndpointResponse(BaseModel):
    id: str
    url: str
    enabled: bool
    created_at: str
    secret: str | None = None


class WebhookSecretRotationResponse(BaseModel):
    endpoint_id: str
    secret: str
    rotated_at: str
    previous_secret_valid_until: str
    grace_period_seconds: int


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


@router.post(
    "/{endpoint_id}/rotate-secret",
    response_model=WebhookSecretRotationResponse,
)
async def rotate_webhook_secret(endpoint_id: str, request: Request):
    """Rotate one tenant-owned endpoint secret and allow 24h for in-flight requests."""
    import secrets

    from fringepay.config import get_settings
    from fringepay.pii import WebhookSecretCipher

    tenant_id = request.state.tenant_id
    settings = get_settings()
    cipher = WebhookSecretCipher(
        settings.webhook_secret_encryption_key,
        required=settings.environment in {"staging", "production"},
    )
    now = datetime.now(UTC)
    valid_until = now + SECRET_ROTATION_GRACE
    new_secret = "fpwhsec_" + secrets.token_urlsafe(32)
    database = request.app.state.database

    async with database.sessions() as session:
        async with session.begin():
            endpoint = await session.scalar(
                select(MerchantWebhookEndpointRow)
                .where(
                    MerchantWebhookEndpointRow.id == endpoint_id,
                    MerchantWebhookEndpointRow.tenant_id == tenant_id,
                )
                .with_for_update()
            )
            if endpoint is None:
                raise HTTPException(status_code=404, detail="webhook endpoint not found")
            if not endpoint.enabled:
                raise HTTPException(
                    status_code=409,
                    detail="disabled webhook endpoints cannot rotate secrets",
                )
            endpoint.secret_encrypted = cipher.encrypt(new_secret)
            session.add(WebhookSecretRotationRow(
                id=str(uuid4()),
                tenant_id=tenant_id,
                endpoint_id=endpoint_id,
                rotated_at=now,
                previous_secret_valid_until=valid_until,
            ))

    return WebhookSecretRotationResponse(
        endpoint_id=endpoint_id,
        secret=new_secret,
        rotated_at=now.isoformat(),
        previous_secret_valid_until=valid_until.isoformat(),
        grace_period_seconds=int(SECRET_ROTATION_GRACE.total_seconds()),
    )


@router.delete("/{endpoint_id}", status_code=status.HTTP_204_NO_CONTENT)
async def disable_webhook_endpoint(endpoint_id: str, request: Request) -> None:
    """Disable a tenant-owned endpoint without deleting its delivery history."""
    repository: PaymentRepository = request.app.state.repository
    disabled = await repository.disable_webhook_endpoint(
        request.state.tenant_id, endpoint_id
    )
    if not disabled:
        raise HTTPException(status_code=404, detail="webhook endpoint not found")
