"""HTTP routes for asynchronous sandbox payment operations."""

import hashlib
import hmac
import json
import secrets
from typing import Annotated

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, status
from pydantic import BaseModel, Field, ValidationError

from fringepay.config import get_settings
from fringepay.daraja import DarajaProvider
from fringepay.domain import InvalidPaymentTransition, Money, PaymentStatus
from fringepay.persistence import (
    PaymentRepository,
    PersistentIdempotencyConflict,
    WebhookReplayConflict,
)
from fringepay.providers import ProviderTemporaryError
from fringepay.queries import list_tenant_payments
from fringepay.service import CreatePayment
from fringepay.webhooks import InvalidWebhookSignature, verify_hmac_webhook


async def require_api_key(
    request: Request,
    api_key: str | None = Header(default=None, alias="X-API-Key"),
) -> None:
    """Resolve a tenant from a hashed, revocable API credential."""
    if api_key is None:
        raise HTTPException(status_code=401, detail="invalid or missing API key")
    repository: PaymentRepository = request.app.state.repository
    tenant_id = await repository.authenticate_api_key(api_key)
    if tenant_id is None:
        raise HTTPException(status_code=401, detail="invalid or missing API key")
    request.state.tenant_id = tenant_id
    request.state.api_key = api_key


router = APIRouter(
    prefix="/payments",
    tags=["payments"],
    dependencies=[Depends(require_api_key)],
)


class ApiKeyRotationBody(BaseModel):
    label: str = Field(min_length=1, max_length=64)


class ApiKeyRevokeBody(BaseModel):
    reason: str = Field(min_length=1, max_length=256)


class CreatePaymentBody(BaseModel):
    amount_minor: int = Field(gt=0, strict=True)
    currency: str = Field(pattern=r"^[A-Z]{3}$")
    reference: str = Field(min_length=1, max_length=128)
    phone_number: str | None = Field(default=None, pattern=r"^254[17]\d{8}$")


class PaymentResponse(BaseModel):
    id: str
    amount_minor: int
    currency: str
    reference: str
    provider: str
    provider_reference: str | None
    status: str

    @classmethod
    def from_domain(cls, payment):
        return cls(
            id=payment.id,
            amount_minor=payment.amount.minor_units,
            currency=payment.amount.currency,
            reference=payment.reference,
            provider=payment.provider,
            provider_reference=payment.provider_reference,
            status=payment.status.value,
        )


class PaymentListResponse(BaseModel):
    items: list[PaymentResponse]
    limit: int
    offset: int
    total: int


class OperatorApiKeyIssueBody(BaseModel):
    label: str = Field(min_length=1, max_length=64)
    reason: str = Field(min_length=1, max_length=256)


async def require_operator_token(
    request: Request,
) -> None:
    """Authenticate a named operator credential and attach its audit identity."""
    settings = get_settings()
    if not settings.operator_api_token and not settings.operator_api_tokens:
        raise HTTPException(status_code=503, detail="operator API is not configured")
    if operator_token is None:
        raise HTTPException(status_code=401, detail="invalid or missing operator token")

    matched_operator: str | None = None
    for operator_id, configured_token in settings.operator_api_tokens.items():
        if secrets.compare_digest(operator_token, configured_token):
            matched_operator = operator_id
    if matched_operator is None and settings.operator_api_token and secrets.compare_digest(
        operator_token, settings.operator_api_token
    ):
        matched_operator = "operator-token"
    if matched_operator is None:
        raise HTTPException(status_code=401, detail="invalid or missing operator token")
    request.state.operator_id = matched_operator


operator_router = APIRouter(
    prefix="/operator",
    tags=["operator administration"],
    dependencies=[Depends(require_operator_token)],
)


@operator_router.get("/tenants/{tenant_id}/api-keys")
async def operator_list_api_keys(
    tenant_id: str,
    request: Request,
    limit: Annotated[int, Query(ge=1, le=100)] = 100,
) -> dict[str, object]:
    """List safe credential metadata for a tenant; never return key material."""
    repository: PaymentRepository = request.app.state.repository
    try:
        keys = await repository.list_api_keys(tenant_id, None, limit=limit)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="tenant not found") from exc
    return {"items": keys, "count": len(keys), "limit": limit}


@operator_router.get("/tenants/{tenant_id}/api-keys/audit")
async def operator_list_api_key_audit(
    tenant_id: str,
    request: Request,
    limit: Annotated[int, Query(ge=1, le=100)] = 100,
) -> dict[str, object]:
    """Read a tenant's credential lifecycle audit history."""
    repository: PaymentRepository = request.app.state.repository
    try:
        events = await repository.api_key_audit_history(tenant_id, limit=limit)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="tenant not found") from exc
    return {"items": events, "count": len(events), "limit": limit}


@operator_router.post(
    "/tenants/{tenant_id}/api-keys/{credential_id}/revoke"
)
async def operator_revoke_api_key(
    tenant_id: str,
    credential_id: str,
    body: ApiKeyRevokeBody,
    request: Request,
    operator_token: str | None = Header(default=None, alias="X-Operator-Token"),
) -> dict[str, str | bool]:
    """Revoke a tenant credential through the separately authenticated control plane."""
    repository: PaymentRepository = request.app.state.repository
    try:
        revoked = await repository.revoke_api_key_by_id(
            tenant_id,
            credential_id,
            None,
            request.state.operator_id,
            body.reason,
        )
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    if not revoked:
        raise HTTPException(status_code=404, detail="API key not found")
    return {"revoked": True, "credential_id": credential_id}


@operator_router.post("/tenants/{tenant_id}/api-keys", status_code=201)
async def operator_issue_api_key(
    tenant_id: str,
    body: OperatorApiKeyIssueBody,
    request: Request,
    operator_token: str | None = Header(default=None, alias="X-Operator-Token"),
) -> dict[str, str | bool]:
    """Issue a tenant API key using the separately configured operator credential."""
    configured_token = get_settings().operator_api_token
    if not configured_token:
        raise HTTPException(status_code=503, detail="operator API is not configured")
    if operator_token is None or not secrets.compare_digest(
        operator_token, configured_token
    ):
        raise HTTPException(status_code=401, detail="invalid or missing operator token")
    repository: PaymentRepository = request.app.state.repository
    try:
        api_key = await repository.issue_api_key_with_audit(
            tenant_id, body.label, request.state.operator_id, body.reason
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="tenant not found") from exc
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return {
        "issued": True,
        "api_key": api_key,
        "key_prefix": api_key[:24],
        "message": "Store this key securely; it will not be shown again.",
    }


api_key_router = APIRouter(
    prefix="/api-keys",
    tags=["API credentials"],
    dependencies=[Depends(require_api_key)],
)


@api_key_router.get("")
async def list_api_keys(request: Request) -> dict[str, object]:
    """List credential metadata for the authenticated tenant; never return hashes."""
    repository: PaymentRepository = request.app.state.repository
    keys = await repository.list_api_keys(
        request.state.tenant_id, request.state.api_key
    )
    return {"items": keys, "count": len(keys)}


@api_key_router.get("/audit")
async def list_api_key_audit(request: Request) -> dict[str, object]:
    """Return tenant-scoped credential lifecycle audit events."""
    repository: PaymentRepository = request.app.state.repository
    events = await repository.api_key_audit_history(request.state.tenant_id)
    return {"items": events, "count": len(events)}


@api_key_router.post("/{credential_id}/revoke")
async def revoke_api_key(
    credential_id: str, body: ApiKeyRevokeBody, request: Request
) -> dict[str, str | bool]:
    """Revoke a different credential owned by the authenticated tenant."""
    repository: PaymentRepository = request.app.state.repository
    actor = f"api_key:{request.state.api_key[:24]}"
    try:
        revoked = await repository.revoke_api_key_by_id(
            request.state.tenant_id,
            credential_id,
            request.state.api_key,
            actor,
            body.reason,
        )
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    if not revoked:
        raise HTTPException(status_code=404, detail="API key not found")
    return {"revoked": True, "credential_id": credential_id}


@api_key_router.post("/rotate")
async def rotate_api_key(
    body: ApiKeyRotationBody, request: Request
) -> dict[str, str | bool]:
    """Atomically replace the credential used for this authenticated request."""
    repository: PaymentRepository = request.app.state.repository
    try:
        replacement = await repository.rotate_api_key(
            request.state.tenant_id,
            request.state.api_key,
            body.label,
        )
    except (KeyError, ValueError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return {
        "rotated": True,
        "api_key": replacement,
        "key_prefix": replacement[:24],
        "message": "Store this key securely; it will not be shown again.",
    }


@router.post("", response_model=PaymentResponse, status_code=status.HTTP_202_ACCEPTED)
async def create_payment(
    body: CreatePaymentBody,
    request: Request,
    idempotency_key: str = Header(alias="Idempotency-Key", min_length=1, max_length=128),
) -> PaymentResponse:
    """Reserve a payment and enqueue dispatch; provider I/O is worker-only.

    Returning after the durable reservation prevents a slow or unavailable provider
    from holding an HTTP request open. The outbox worker owns all provider dispatch.
    """
    repository: PaymentRepository = request.app.state.repository
    settings = get_settings()
    if settings.default_provider == "daraja" and body.phone_number is None:
        raise HTTPException(status_code=422, detail="phone_number is required for Daraja STK Push")
    create_request = CreatePayment(
        amount=Money(minor_units=body.amount_minor, currency=body.currency),
        reference=body.reference,
        phone_number=body.phone_number,
    )
    try:
        payment, _ = await repository.reserve(
            create_request,
            idempotency_key,
            provider=settings.default_provider,
            tenant_id=request.state.tenant_id,
        )
    except PersistentIdempotencyConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except (KeyError, ValueError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return PaymentResponse.from_domain(payment)


@router.get("", response_model=PaymentListResponse)
async def list_payments(
    request: Request,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
    offset: Annotated[int, Query(ge=0, le=100000)] = 0,
    payment_status: Annotated[PaymentStatus | None, Query(alias="status")] = None,
) -> PaymentListResponse:
    """List only the authenticated tenant's payments with bounded pagination."""
    repository: PaymentRepository = request.app.state.repository
    payments, total = await list_tenant_payments(
        repository,
        request.state.tenant_id,
        limit=limit,
        offset=offset,
        payment_status=payment_status,
    )
    return PaymentListResponse(
        items=[PaymentResponse.from_domain(payment) for payment in payments],
        limit=limit,
        offset=offset,
        total=total,
    )


@router.get("/{payment_id}", response_model=PaymentResponse)
async def get_payment(payment_id: str, request: Request) -> PaymentResponse:
    repository: PaymentRepository = request.app.state.repository
    payment = await repository.get(payment_id, request.state.tenant_id)
    if payment is None:
        raise HTTPException(status_code=404, detail="payment not found")
    return PaymentResponse.from_domain(payment)


webhook_router = APIRouter(prefix="/webhooks", tags=["webhooks"])


class ProviderWebhookBody(BaseModel):
    payment_id: str = Field(min_length=1, max_length=36)
    status: PaymentStatus


@webhook_router.post("/daraja")
async def receive_daraja_webhook(request: Request) -> dict[str, str | bool]:
    """Use the callback only as a signal; verify final status with Daraja's query API."""
    settings = get_settings()
    if settings.default_provider != "daraja":
        raise HTTPException(status_code=503, detail="Daraja provider is not enabled")
    callback_token = request.query_params.get("token", "")
    if not settings.daraja_callback_secret or not hmac.compare_digest(
        callback_token, settings.daraja_callback_secret
    ):
        raise HTTPException(status_code=401, detail="invalid Daraja callback token")
    raw_body = await request.body()
    try:
        payload = json.loads(raw_body)
        callback = payload["Body"]["stkCallback"]
        checkout_request_id = callback["CheckoutRequestID"]
        if not isinstance(checkout_request_id, str) or not checkout_request_id:
            raise ValueError("missing checkout request ID")
    except (ValueError, KeyError, TypeError, json.JSONDecodeError) as exc:
        raise HTTPException(status_code=422, detail="invalid Daraja callback payload") from exc

    repository: PaymentRepository = request.app.state.repository
    payment = await repository.get_by_provider_reference("daraja", checkout_request_id)
    if payment is None:
        # Acknowledge unknown callbacks without exposing whether a payment exists.
        return {"accepted": True, "matched": False, "status": "unmatched"}

    try:
        provider = DarajaProvider(settings)
    except ValueError as exc:
        raise HTTPException(
            status_code=503,
            detail="Daraja callback verification is not configured",
        ) from exc
    try:
        verified_status = await provider.query_stk_status(checkout_request_id)
    except ProviderTemporaryError:
        return {"accepted": True, "matched": True, "status": "verification_pending"}
    finally:
        await provider.aclose()

    if verified_status is None:
        return {"accepted": True, "matched": True, "status": "verification_pending"}

    verified_payload = f"{checkout_request_id}:{verified_status.value}".encode()
    payload_hash = hashlib.sha256(verified_payload).hexdigest()
    try:
        updated, created = await repository.apply_provider_webhook(
            "daraja",
            checkout_request_id,
            payload_hash,
            payment.id,
            verified_status,
        )
    except WebhookReplayConflict as exc:
        raise HTTPException(status_code=409, detail="conflicting Daraja callback") from exc
    except (InvalidPaymentTransition, ValueError) as exc:
        raise HTTPException(status_code=409, detail="invalid Daraja payment transition") from exc

    return {
        "accepted": True,
        "matched": True,
        "duplicate": not created,
        "payment_id": updated.id,
        "status": updated.status.value,
    }


@webhook_router.post("/{provider}")
async def receive_provider_webhook(
    provider: str,
    request: Request,
    signature: str = Header(alias="X-FringePay-Signature"),
    event_id: str = Header(alias="X-Provider-Event-Id", min_length=1, max_length=128),
) -> dict[str, str | bool]:
    """Accept a signed sandbox callback with durable event replay protection."""
    settings = get_settings()
    if provider != "sandbox":
        raise HTTPException(status_code=404, detail="provider webhook is not configured")
    if not settings.sandbox_webhook_secret:
        raise HTTPException(status_code=503, detail="sandbox webhook is not configured")

    raw_body = await request.body()
    try:
        verify_hmac_webhook(
            settings.sandbox_webhook_secret,
            signature,
            raw_body,
            tolerance_seconds=settings.webhook_tolerance_seconds,
        )
    except InvalidWebhookSignature as exc:
        raise HTTPException(status_code=401, detail="invalid webhook signature") from exc

    try:
        body = ProviderWebhookBody.model_validate_json(raw_body)
    except ValidationError as exc:
        raise HTTPException(status_code=422, detail="invalid webhook payload") from exc

    repository: PaymentRepository = request.app.state.repository
    payload_hash = hashlib.sha256(raw_body).hexdigest()
    try:
        payment, created = await repository.apply_provider_webhook(
            provider,
            event_id,
            payload_hash,
            body.payment_id,
            body.status,
        )
    except WebhookReplayConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="payment not found") from exc
    except (InvalidPaymentTransition, ValueError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc

    return {
        "accepted": True,
        "duplicate": not created,
        "payment_id": payment.id,
        "status": payment.status.value,
    }
