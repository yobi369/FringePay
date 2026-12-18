"""Async SQLAlchemy persistence and transactional idempotency primitives."""

from __future__ import annotations

import hashlib
import hmac
import json
import secrets
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from uuid import uuid4

from sqlalchemy import (
    BigInteger,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    PrimaryKeyConstraint,
    String,
    Text,
    UniqueConstraint,
    func,
    select,
    text,
    update,
)
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from fringepay.config import get_settings
from fringepay.domain import Money, Payment, PaymentStatus
from fringepay.ledger import EntrySide, Journal
from fringepay.pii import PhoneNumberCipher, WebhookSecretCipher
from fringepay.reconciliation import (
    SettlementConflict,
    SettlementLine,
    SettlementStatus,
)
from fringepay.service import CreatePayment

LATEST_SCHEMA_REVISION = "0014_api_credential_audit"


class Base(DeclarativeBase):
    """Base metadata for FringePay persistence models."""


class TenantRow(Base):
    __tablename__ = "tenants"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="active")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(UTC), nullable=False
    )


class TenantStatusEventRow(Base):
    __tablename__ = "tenant_status_events"
    __table_args__ = (
        Index(
            "ix_tenant_status_events_tenant_changed_at",
            "tenant_id",
            "changed_at",
        ),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("tenants.id", ondelete="RESTRICT"), nullable=False
    )
    previous_status: Mapped[str] = mapped_column(String(16), nullable=False)
    new_status: Mapped[str] = mapped_column(String(16), nullable=False)
    actor: Mapped[str] = mapped_column(String(128), nullable=False)
    reason: Mapped[str] = mapped_column(String(256), nullable=False)
    changed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(UTC), nullable=False
    )


class ApiCredentialRow(Base):
    __tablename__ = "api_credentials"
    __table_args__ = (
        UniqueConstraint("tenant_id", "id", name="uq_api_credentials_tenant_id"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("tenants.id", ondelete="RESTRICT"), nullable=False
    )
    key_prefix: Mapped[str] = mapped_column(String(24), nullable=False, index=True)
    key_hash: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    label: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(UTC), nullable=False
    )
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class ApiCredentialEventRow(Base):
    __tablename__ = "api_credential_events"
    __table_args__ = (
        ForeignKeyConstraint(
            ["tenant_id", "credential_id"],
            ["api_credentials.tenant_id", "api_credentials.id"],
            ondelete="RESTRICT",
        ),
        Index(
            "ix_api_credential_events_tenant_time",
            "tenant_id",
            "occurred_at",
        ),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String(36), nullable=False)
    credential_id: Mapped[str] = mapped_column(String(36), nullable=False)
    action: Mapped[str] = mapped_column(String(24), nullable=False)
    actor: Mapped[str] = mapped_column(String(128), nullable=False)
    reason: Mapped[str] = mapped_column(String(256), nullable=False)
    occurred_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(UTC), nullable=False
    )


class PaymentRow(Base):
    __tablename__ = "payments"
    __table_args__ = (
        UniqueConstraint(
            "tenant_id", "provider", "provider_reference",
            name="uq_payment_tenant_provider_reference",
        ),
        UniqueConstraint("tenant_id", "id", name="uq_payments_tenant_id"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("tenants.id", ondelete="RESTRICT"), nullable=False
    )
    amount_minor: Mapped[int] = mapped_column(BigInteger, nullable=False)
    currency: Mapped[str] = mapped_column(String(3), nullable=False)
    reference: Mapped[str] = mapped_column(String(128), nullable=False)
    phone_number: Mapped[str | None] = mapped_column(String(512))
    provider: Mapped[str] = mapped_column(String(64), nullable=False)
    provider_reference: Mapped[str | None] = mapped_column(String(128))
    status: Mapped[str] = mapped_column(String(20), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(UTC), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(UTC),
        onupdate=lambda: datetime.now(UTC),
        nullable=False,
    )


class IdempotencyRow(Base):
    __tablename__ = "idempotency_keys"

    tenant_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("tenants.id", ondelete="RESTRICT"), primary_key=True
    )
    key: Mapped[str] = mapped_column(String(128), primary_key=True)
    request_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    payment_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("payments.id", ondelete="RESTRICT"), unique=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(UTC), nullable=False
    )



class ProviderDispatchOutboxRow(Base):
    __tablename__ = "provider_dispatch_outbox"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    payment_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("payments.id", ondelete="RESTRICT"), unique=True
    )
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="pending")
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    available_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(UTC), nullable=False
    )
    locked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_error_code: Mapped[str | None] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(UTC), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(UTC),
        onupdate=lambda: datetime.now(UTC),
        nullable=False,
    )


class WorkerHeartbeatRow(Base):
    __tablename__ = "worker_heartbeats"

    worker_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    hostname: Mapped[str] = mapped_column(String(128), nullable=False)
    process_id: Mapped[int] = mapped_column(Integer, nullable=False)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    last_seen_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, index=True
    )
    stopped_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class LedgerAccountRow(Base):
    __tablename__ = "ledger_accounts"
    __table_args__ = (
        PrimaryKeyConstraint("tenant_id", "code", name="pk_ledger_accounts"),
        ForeignKeyConstraint(
            ["tenant_id"], ["tenants.id"], ondelete="RESTRICT"
        ),
    )

    tenant_id: Mapped[str] = mapped_column(String(36), nullable=False)
    code: Mapped[str] = mapped_column(String(64), nullable=False)
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    currency: Mapped[str] = mapped_column(String(3), nullable=False)
    normal_side: Mapped[str] = mapped_column(String(6), nullable=False)


class LedgerTransactionRow(Base):
    __tablename__ = "ledger_transactions"
    __table_args__ = (
        UniqueConstraint("tenant_id", "reference", name="uq_ledger_tenant_reference"),
        ForeignKeyConstraint(
            ["tenant_id"], ["tenants.id"], ondelete="RESTRICT"
        ),
        UniqueConstraint("tenant_id", "id", name="uq_ledger_tenant_id"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String(36), nullable=False)
    reference: Mapped[str] = mapped_column(String(128), nullable=False)
    request_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    currency: Mapped[str] = mapped_column(String(3), nullable=False)
    description: Mapped[str] = mapped_column(String(256), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(UTC), nullable=False
    )


class LedgerEntryRow(Base):
    __tablename__ = "ledger_entries"
    __table_args__ = (
        ForeignKeyConstraint(
            ["tenant_id", "transaction_id"],
            ["ledger_transactions.tenant_id", "ledger_transactions.id"],
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["tenant_id", "account_code"],
            ["ledger_accounts.tenant_id", "ledger_accounts.code"],
            ondelete="RESTRICT",
        ),
        UniqueConstraint("tenant_id", "transaction_id", "account_code"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String(36), nullable=False)
    transaction_id: Mapped[str] = mapped_column(String(36), nullable=False)
    account_code: Mapped[str] = mapped_column(String(64), nullable=False)
    side: Mapped[str] = mapped_column(String(6), nullable=False)
    amount_minor: Mapped[int] = mapped_column(BigInteger, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(UTC), nullable=False
    )


class ProviderWebhookEventRow(Base):
    __tablename__ = "provider_webhook_events"
    __table_args__ = (
        UniqueConstraint("provider", "event_id", name="uq_provider_webhook_event"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    provider: Mapped[str] = mapped_column(String(64), nullable=False)
    event_id: Mapped[str] = mapped_column(String(128), nullable=False)
    payload_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    payment_id: Mapped[str] = mapped_column(String(36), nullable=False)
    received_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(UTC), nullable=False
    )


class MerchantWebhookEndpointRow(Base):
    __tablename__ = "merchant_webhook_endpoints"
    __table_args__ = (
        UniqueConstraint("tenant_id", "id", name="uq_webhook_endpoints_tenant_id"),
        Index("ix_merchant_webhook_endpoints_tenant_enabled", "tenant_id", "enabled"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("tenants.id", ondelete="RESTRICT"), nullable=False
    )
    url: Mapped[str] = mapped_column(String(2048), nullable=False)
    secret_encrypted: Mapped[str] = mapped_column(Text, nullable=False)
    enabled: Mapped[bool] = mapped_column(default=True, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(UTC), nullable=False
    )
    disabled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class MerchantWebhookDeliveryRow(Base):
    __tablename__ = "merchant_webhook_deliveries"
    __table_args__ = (
        ForeignKeyConstraint(
            ["tenant_id", "endpoint_id"],
            ["merchant_webhook_endpoints.tenant_id", "merchant_webhook_endpoints.id"],
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["tenant_id", "payment_id"],
            ["payments.tenant_id", "payments.id"],
            ondelete="RESTRICT",
        ),
        UniqueConstraint("endpoint_id", "event_id", name="uq_merchant_webhook_endpoint_event"),
        UniqueConstraint("tenant_id", "id", name="uq_webhook_deliveries_tenant_id"),
        Index("ix_merchant_webhook_deliveries_due", "status", "available_at"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    endpoint_id: Mapped[str] = mapped_column(String(36), nullable=False)
    tenant_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("tenants.id", ondelete="RESTRICT"), nullable=False
    )
    payment_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("payments.id", ondelete="RESTRICT"), nullable=False
    )
    event_id: Mapped[str] = mapped_column(String(36), nullable=False)
    event_type: Mapped[str] = mapped_column(String(64), nullable=False)
    payload: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="pending")
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    replay_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    available_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(UTC), nullable=False
    )
    locked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    response_status: Mapped[int | None] = mapped_column(Integer)
    last_error_code: Mapped[str | None] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(UTC), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(UTC),
        onupdate=lambda: datetime.now(UTC), nullable=False
    )



class MerchantWebhookAttemptRow(Base):
    __tablename__ = "merchant_webhook_attempts"
    __table_args__ = (
        ForeignKeyConstraint(
            ["tenant_id", "delivery_id"],
            ["merchant_webhook_deliveries.tenant_id", "merchant_webhook_deliveries.id"],
            ondelete="RESTRICT",
        ),
        UniqueConstraint("delivery_id", "attempt_number", name="uq_webhook_attempt_sequence"),
        Index("ix_webhook_attempts_delivery", "delivery_id", "attempt_number"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String(36), nullable=False)
    delivery_id: Mapped[str] = mapped_column(String(36), nullable=False)
    attempt_number: Mapped[int] = mapped_column(Integer, nullable=False)
    outcome: Mapped[str] = mapped_column(String(24), nullable=False, default="processing")
    response_status: Mapped[int | None] = mapped_column(Integer)
    error_code: Mapped[str | None] = mapped_column(String(64))
    started_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(UTC), nullable=False
    )
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class WebhookReplayConflict(ValueError):
    """Raised when a provider reuses an event ID for different content."""


class SettlementRecordRow(Base):
    __tablename__ = "settlement_records"
    __table_args__ = (
        UniqueConstraint(
            "tenant_id",
            "provider",
            "provider_reference",
            name="uq_settlement_provider_reference",
        ),
        ForeignKeyConstraint(
            ["tenant_id"], ["tenants.id"], ondelete="RESTRICT"
        ),
        ForeignKeyConstraint(
            ["tenant_id", "payment_id"],
            ["payments.tenant_id", "payments.id"],
            ondelete="RESTRICT",
        ),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String(36), nullable=False)
    provider: Mapped[str] = mapped_column(String(64), nullable=False)
    provider_reference: Mapped[str] = mapped_column(String(128), nullable=False)
    amount_minor: Mapped[int] = mapped_column(BigInteger, nullable=False)
    currency: Mapped[str] = mapped_column(String(3), nullable=False)
    settled_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    source_reference: Mapped[str] = mapped_column(String(128), nullable=False)
    payload_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    payment_id: Mapped[str | None] = mapped_column(String(36))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(UTC), nullable=False
    )


class PersistentIdempotencyConflict(ValueError):
    """Raised when a durable idempotency key is reused with a different request."""


class Database:
    """Owns an async engine and session factory; callers control its lifecycle."""

    def __init__(self, url: str, *, echo: bool = False) -> None:
        self.engine: AsyncEngine = create_async_engine(url, echo=echo, pool_pre_ping=True)
        self.sessions = async_sessionmaker(self.engine, expire_on_commit=False)

    async def create_schema(self) -> None:
        """Create and seed local development schema; deployments use migrations."""
        async with self.engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        async with self.sessions() as session:
            async with session.begin():
                tenant = await session.get(TenantRow, "local")
                if tenant is None:
                    session.add(TenantRow(id="local", name="Local Development"))
                    await session.flush()
                local_key_hash = hashlib.sha256(
                    b"local-development-key"
                ).hexdigest()
                credential = await session.scalar(
                    select(ApiCredentialRow).where(
                        ApiCredentialRow.key_hash == local_key_hash
                    )
                )
                if credential is None:
                    session.add(
                        ApiCredentialRow(
                            id=str(uuid4()),
                            tenant_id="local",
                            key_prefix="local-development-key",
                            key_hash=local_key_hash,
                            label="Local development key",
                        )
                    )

    async def verify_schema_revision(self, expected_revision: str) -> None:
        """Fail startup when a deployed database has not reached the expected schema."""
        async with self.engine.connect() as connection:
            result = await connection.execute(
                text("SELECT version_num FROM alembic_version")
            )
            revisions = result.scalars().all()
        if revisions != [expected_revision]:
            raise RuntimeError(
                f"database schema revision mismatch: expected {expected_revision}"
            )

    async def close(self) -> None:
        await self.engine.dispose()


class PaymentRepository:
    """Durable payment storage with a database-enforced idempotency key."""

    def __init__(self, database: Database) -> None:
        self.database = database
        settings = get_settings()
        self.phone_cipher = PhoneNumberCipher(
            settings.pii_encryption_key,
            required=settings.environment in {"staging", "production"},
        )
        self.webhook_secret_cipher = WebhookSecretCipher(
            settings.webhook_secret_encryption_key
        )

    @staticmethod
    def _request_hash(request: CreatePayment) -> str:
        payload = {
            "amount_minor": request.amount.minor_units,
            "currency": request.amount.currency,
            "reference": request.reference,
            "phone_number": request.phone_number,
        }
        canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    def _to_domain(self, row: PaymentRow) -> Payment:
        return Payment(
            id=row.id,
            amount=Money(row.amount_minor, row.currency),
            reference=row.reference,
            provider=row.provider,
            provider_reference=row.provider_reference,
            status=PaymentStatus(row.status),
            phone_number=self.phone_cipher.decrypt(row.phone_number),
        )

    async def reserve(
        self,
        request: CreatePayment,
        idempotency_key: str,
        provider: str = "sandbox",
        tenant_id: str = "local",
    ) -> tuple[Payment, bool]:
        """Persist a payment reservation once; return (payment, newly_created).

        The unique key is enforced by the database, so concurrent workers cannot
        independently reserve two payments for the same idempotency key.
        """
        if not idempotency_key or len(idempotency_key) > 128:
            raise ValueError("idempotency key must contain 1 to 128 characters")
        request_hash = self._request_hash(request)
        try:
            async with self.database.sessions() as session:
                async with session.begin():
                    existing = await session.get(
                        IdempotencyRow, (tenant_id, idempotency_key)
                    )
                    if existing is not None:
                        if existing.request_hash != request_hash:
                            raise PersistentIdempotencyConflict(
                                "idempotency key was already used for another request"
                            )
                        row = await session.get(PaymentRow, existing.payment_id)
                        if row is None:
                            raise RuntimeError("idempotency record has no payment")
                        if row.tenant_id != tenant_id:
                            raise PersistentIdempotencyConflict(
                                "idempotency key is already in use"
                            )
                        return self._to_domain(row), False

                    payment_id = str(uuid4())
                    row = PaymentRow(
                        id=payment_id,
                        tenant_id=tenant_id,
                        amount_minor=request.amount.minor_units,
                        currency=request.amount.currency,
                        reference=request.reference,
                        phone_number=self.phone_cipher.encrypt(request.phone_number),
                        provider=provider,
                        provider_reference=None,
                        status=PaymentStatus.PENDING.value,
                    )
                    session.add(row)
                    await session.flush()
                    session.add(
                        IdempotencyRow(
                            tenant_id=tenant_id,
                            key=idempotency_key,
                            request_hash=request_hash,
                            payment_id=payment_id,
                        )
                    )
                    session.add(
                        ProviderDispatchOutboxRow(
                            id=str(uuid4()),
                            payment_id=payment_id,
                            status="pending",
                        )
                    )
                    await session.flush()
                    return self._to_domain(row), True
        except IntegrityError:
            # A competing transaction may have inserted the same key first.
            async with self.database.sessions() as session:
                existing = await session.get(
                    IdempotencyRow, (tenant_id, idempotency_key)
                )
                if existing is None:
                    raise
                if existing.request_hash != request_hash:
                    raise PersistentIdempotencyConflict(
                        "idempotency key was already used for another request"
                    ) from None
                row = await session.get(PaymentRow, existing.payment_id)
                if row is None:
                    raise RuntimeError("idempotency record has no payment") from None
                if row.tenant_id != tenant_id:
                    raise PersistentIdempotencyConflict(
                        "idempotency key is already in use"
                    ) from None
                return self._to_domain(row), False

    async def apply_provider_result(
        self,
        payment_id: str,
        status: PaymentStatus,
        provider_reference: str | None,
    ) -> Payment:
        async with self.database.sessions() as session:
            async with session.begin():
                row = await session.get(PaymentRow, payment_id)
                if row is None:
                    raise KeyError(f"payment not found: {payment_id}")
                current = self._to_domain(row)
                updated = current.transition_to(status)
                row.status = updated.status.value
                row.provider_reference = provider_reference
                row.updated_at = datetime.now(UTC)
                if current.status is not updated.status:
                    await self._enqueue_merchant_webhook_deliveries(
                        session, row, current.status.value, updated.status.value
                    )
                await session.flush()
                return replace(updated, provider_reference=provider_reference)



    async def claim_dispatch(
        self, payment_id: str
    ) -> tuple[str, Payment] | None:
        """Atomically claim a pending/retry dispatch for one payment."""
        now = datetime.now(UTC)
        async with self.database.sessions() as session:
            async with session.begin():
                statement = (
                    update(ProviderDispatchOutboxRow)
                    .where(
                        ProviderDispatchOutboxRow.payment_id == payment_id,
                        ProviderDispatchOutboxRow.status.in_(("pending", "retry")),
                        ProviderDispatchOutboxRow.available_at <= now,
                    )
                    .values(
                        status="processing",
                        attempts=ProviderDispatchOutboxRow.attempts + 1,
                        locked_at=now,
                        updated_at=now,
                    )
                    .returning(ProviderDispatchOutboxRow.id)
                )
                result = await session.execute(statement)
                outbox_id = result.scalar_one_or_none()
                if outbox_id is None:
                    return None
                payment_row = await session.get(PaymentRow, payment_id)
                if payment_row is None:
                    raise RuntimeError("outbox event has no payment")
                return outbox_id, self._to_domain(payment_row)

    async def complete_dispatch(
        self,
        outbox_id: str,
        status: PaymentStatus,
        provider_reference: str | None,
    ) -> Payment:
        """Commit provider result and outbox completion atomically."""
        async with self.database.sessions() as session:
            async with session.begin():
                event = await session.get(ProviderDispatchOutboxRow, outbox_id)
                if event is None or event.status != "processing":
                    raise ValueError("dispatch event is not claimed")
                payment_row = await session.get(PaymentRow, event.payment_id)
                if payment_row is None:
                    raise RuntimeError("outbox event has no payment")
                current = self._to_domain(payment_row)
                updated = current.transition_to(status)
                payment_row.status = updated.status.value
                payment_row.provider_reference = provider_reference
                payment_row.updated_at = datetime.now(UTC)
                event.status = "completed"
                event.locked_at = None
                event.last_error_code = None
                if current.status is not updated.status:
                    await self._enqueue_merchant_webhook_deliveries(
                        session, payment_row, current.status.value, updated.status.value
                    )
                event.updated_at = datetime.now(UTC)
                await session.flush()
                return replace(updated, provider_reference=provider_reference)


    async def claim_next_dispatch(self) -> tuple[str, Payment] | None:
        """Atomically claim the oldest due outbox event for a worker."""
        now = datetime.now(UTC)
        async with self.database.sessions() as session:
            async with session.begin():
                next_event = (
                    select(ProviderDispatchOutboxRow.id)
                    .where(
                        ProviderDispatchOutboxRow.status.in_(("pending", "retry")),
                        ProviderDispatchOutboxRow.available_at <= now,
                    )
                    .order_by(ProviderDispatchOutboxRow.created_at)
                    .limit(1)
                    .scalar_subquery()
                )
                statement = (
                    update(ProviderDispatchOutboxRow)
                    .where(
                        ProviderDispatchOutboxRow.id == next_event,
                        ProviderDispatchOutboxRow.status.in_(("pending", "retry")),
                    )
                    .values(
                        status="processing",
                        attempts=ProviderDispatchOutboxRow.attempts + 1,
                        locked_at=now,
                        updated_at=now,
                    )
                    .returning(
                        ProviderDispatchOutboxRow.id,
                        ProviderDispatchOutboxRow.payment_id,
                    )
                )
                result = await session.execute(statement)
                claimed = result.one_or_none()
                if claimed is None:
                    return None
                payment_row = await session.get(PaymentRow, claimed.payment_id)
                if payment_row is None:
                    raise RuntimeError("outbox event has no payment")
                return claimed.id, self._to_domain(payment_row)

    async def recover_stale_dispatches(self, stale_after_seconds: int = 60) -> int:
        """Recover leases without blindly repeating a possibly accepted live charge."""
        now = datetime.now(UTC)
        cutoff = now - timedelta(seconds=stale_after_seconds)
        recovered = 0
        async with self.database.sessions() as session:
            async with session.begin():
                events = (
                    await session.scalars(
                        select(ProviderDispatchOutboxRow)
                        .where(
                            ProviderDispatchOutboxRow.status == "processing",
                            ProviderDispatchOutboxRow.locked_at < cutoff,
                        )
                        .with_for_update(skip_locked=True)
                    )
                ).all()
                for event in events:
                    payment = await session.get(PaymentRow, event.payment_id)
                    if payment is None:
                        raise RuntimeError("outbox event has no payment")
                    event.locked_at = None
                    event.updated_at = now
                    if (
                        payment.status == PaymentStatus.PENDING.value
                        and payment.provider != "sandbox"
                    ):
                        await self._enqueue_merchant_webhook_deliveries(
                            session,
                            payment,
                            PaymentStatus.PENDING.value,
                            PaymentStatus.PROCESSING.value,
                        )
                    if payment.provider == "sandbox":
                        event.status = "retry"
                        event.available_at = now
                        event.last_error_code = "dispatch_lease_expired"
                    else:
                        # A worker may have crashed after the provider accepted the
                        # request but before the acknowledgement was persisted.
                        # Quarantine this payment for status query/manual resolution.
                        event.status = "unknown"
                        event.last_error_code = "dispatch_lease_expired_unknown"
                        if payment.status == PaymentStatus.PENDING.value:
                            payment.status = PaymentStatus.PROCESSING.value
                            payment.updated_at = now
                    recovered += 1
        return recovered

    async def retry_dispatch(
        self,
        outbox_id: str,
        error_code: str,
        retry_delay_seconds: int | None = None,
    ) -> None:
        """Apply bounded exponential backoff and dead-letter exhausted events."""
        async with self.database.sessions() as session:
            async with session.begin():
                event = await session.get(ProviderDispatchOutboxRow, outbox_id)
                if event is None or event.status != "processing":
                    raise ValueError("dispatch event is not claimed")
                now = datetime.now(UTC)
                if event.attempts >= 12:
                    event.status = "dead_letter"
                else:
                    delay = retry_delay_seconds
                    if delay is None:
                        delay = min(300, 2 ** min(event.attempts, 8))
                    event.status = "retry"
                    event.available_at = now + timedelta(seconds=delay)
                event.locked_at = None
                event.last_error_code = error_code[:64]
                event.updated_at = now

    async def mark_dispatch_unknown(self, outbox_id: str, error_code: str) -> None:
        """Stop automatic retries when a provider may already have accepted a charge."""
        async with self.database.sessions() as session:
            async with session.begin():
                event = await session.get(ProviderDispatchOutboxRow, outbox_id)
                if event is None or event.status != "processing":
                    raise ValueError("dispatch event is not claimed")
                payment = await session.get(PaymentRow, event.payment_id)
                if payment is None:
                    raise RuntimeError("outbox event has no payment")
                if payment.status == PaymentStatus.PENDING.value:
                    payment.status = PaymentStatus.PROCESSING.value
                    payment.updated_at = datetime.now(UTC)
                if payment.status == PaymentStatus.PENDING.value:
                    await self._enqueue_merchant_webhook_deliveries(
                        session,
                        payment,
                        PaymentStatus.PENDING.value,
                        PaymentStatus.PROCESSING.value,
                    )
                event.status = "unknown"
                event.locked_at = None
                event.last_error_code = error_code[:64]
                event.updated_at = datetime.now(UTC)

    async def record_worker_heartbeat(
        self,
        worker_id: str,
        hostname: str,
        process_id: int,
        started_at: datetime,
        *,
        stopped: bool = False,
    ) -> None:
        """Persist a worker liveness signal; a stopped or stale process is not healthy."""
        now = datetime.now(UTC)
        async with self.database.sessions() as session:
            async with session.begin():
                row = await session.get(WorkerHeartbeatRow, worker_id)
                if row is None:
                    session.add(
                        WorkerHeartbeatRow(
                            worker_id=worker_id,
                            hostname=hostname[:128],
                            process_id=process_id,
                            started_at=started_at,
                            last_seen_at=now,
                            stopped_at=now if stopped else None,
                        )
                    )
                else:
                    row.hostname = hostname[:128]
                    row.process_id = process_id
                    row.last_seen_at = now
                    row.stopped_at = now if stopped else None

    async def latest_worker_heartbeat(self) -> dict[str, str | int | datetime | None] | None:
        """Return the most recently observed worker without exposing payment data."""
        async with self.database.sessions() as session:
            row = await session.scalar(
                select(WorkerHeartbeatRow)
                .order_by(WorkerHeartbeatRow.last_seen_at.desc())
                .limit(1)
            )
            if row is None:
                return None
            return {
                "worker_id": row.worker_id,
                "hostname": row.hostname,
                "process_id": row.process_id,
                "started_at": row.started_at,
                "last_seen_at": row.last_seen_at,
                "stopped_at": row.stopped_at,
            }

    async def outbox_summary(self) -> dict[str, object]:
        """Summarize dispatch backlog and unresolved events for operator monitoring."""
        now = datetime.now(UTC)
        async with self.database.sessions() as session:
            rows = await session.execute(
                select(
                    ProviderDispatchOutboxRow.status,
                    func.count(ProviderDispatchOutboxRow.id),
                ).group_by(ProviderDispatchOutboxRow.status)
            )
            counts = {status: int(count) for status, count in rows.all()}
            oldest_due_at = await session.scalar(
                select(func.min(ProviderDispatchOutboxRow.available_at)).where(
                    ProviderDispatchOutboxRow.status.in_(("pending", "retry")),
                    ProviderDispatchOutboxRow.available_at <= now,
                )
            )
            return {"counts": counts, "oldest_due_at": oldest_due_at}

    async def outbox_status(self, outbox_id: str) -> tuple[str, int, str | None] | None:
        async with self.database.sessions() as session:
            event = await session.get(ProviderDispatchOutboxRow, outbox_id)
            if event is None:
                return None
            return event.status, event.attempts, event.last_error_code



    async def apply_provider_webhook(
        self,
        provider: str,
        event_id: str,
        payload_hash: str,
        payment_id: str,
        new_status: PaymentStatus,
    ) -> tuple[Payment, bool]:
        """Apply a verified webhook once, atomically with its replay record."""
        if not provider or len(provider) > 64:
            raise ValueError("provider name must contain 1 to 64 characters")
        if not event_id or len(event_id) > 128:
            raise ValueError("provider event ID must contain 1 to 128 characters")
        try:
            async with self.database.sessions() as session:
                async with session.begin():
                    existing = await session.scalar(
                        select(ProviderWebhookEventRow).where(
                            ProviderWebhookEventRow.provider == provider,
                            ProviderWebhookEventRow.event_id == event_id,
                        )
                    )
                    if existing is not None:
                        if existing.payload_hash != payload_hash:
                            raise WebhookReplayConflict(
                                "provider event ID was reused with a different payload"
                            )
                        payment_row = await session.get(PaymentRow, existing.payment_id)
                        if payment_row is None:
                            raise RuntimeError("webhook event has no payment")
                        return self._to_domain(payment_row), False

                    payment_row = await session.scalar(
                        select(PaymentRow)
                        .where(PaymentRow.id == payment_id)
                        .with_for_update()
                    )
                    if payment_row is None:
                        raise KeyError(f"payment not found: {payment_id}")
                    if payment_row.provider != provider:
                        raise ValueError("webhook provider does not match payment provider")
                    current = self._to_domain(payment_row)
                    updated = current.transition_to(new_status)
                    payment_row.status = updated.status.value
                    payment_row.updated_at = datetime.now(UTC)
                    if current.status is not updated.status:
                        await self._enqueue_merchant_webhook_deliveries(
                            session, payment_row, current.status.value, updated.status.value
                        )
                    session.add(
                        ProviderWebhookEventRow(
                            id=str(uuid4()),
                            provider=provider,
                            event_id=event_id,
                            payload_hash=payload_hash,
                            payment_id=payment_id,
                        )
                    )
                    await session.flush()
                    return updated, True
        except IntegrityError:
            async with self.database.sessions() as session:
                existing = await session.scalar(
                    select(ProviderWebhookEventRow).where(
                        ProviderWebhookEventRow.provider == provider,
                        ProviderWebhookEventRow.event_id == event_id,
                    )
                )
                if existing is None:
                    raise
                if existing.payload_hash != payload_hash:
                    raise WebhookReplayConflict(
                        "provider event ID was reused with a different payload"
                    ) from None
                payment_row = await session.get(PaymentRow, existing.payment_id)
                if payment_row is None:
                    raise RuntimeError("webhook event has no payment") from None
                return self._to_domain(payment_row), False




    async def create_webhook_endpoint(self, tenant_id: str, url: str) -> dict[str, object]:
        """Create a tenant endpoint and return its signing secret exactly once."""
        secret = "fpwhsec_" + secrets.token_urlsafe(32)
        encrypted_secret = self.webhook_secret_cipher.encrypt(secret)
        endpoint_id = str(uuid4())
        now = datetime.now(UTC)
        async with self.database.sessions() as session:
            async with session.begin():
                tenant = await session.get(TenantRow, tenant_id)
                if tenant is None or tenant.status != "active":
                    raise ValueError("active tenant not found")
                endpoint_count = await session.scalar(
                    select(func.count()).select_from(MerchantWebhookEndpointRow).where(
                        MerchantWebhookEndpointRow.tenant_id == tenant_id
                    )
                )
                if int(endpoint_count or 0) >= 10:
                    raise ValueError("tenant webhook endpoint limit reached")
                session.add(
                    MerchantWebhookEndpointRow(
                        id=endpoint_id, tenant_id=tenant_id, url=url,
                        secret_encrypted=encrypted_secret, enabled=True, created_at=now,
                    )
                )
        return {"id": endpoint_id, "url": url, "enabled": True,
                "created_at": now, "secret": secret}

    async def list_webhook_endpoints(self, tenant_id: str) -> list[dict[str, object]]:
        """List endpoint metadata without returning stored signing secrets."""
        async with self.database.sessions() as session:
            rows = (await session.scalars(
                select(MerchantWebhookEndpointRow)
                .where(MerchantWebhookEndpointRow.tenant_id == tenant_id)
                .order_by(MerchantWebhookEndpointRow.created_at.desc())
            )).all()
            return [
                {"id": row.id, "url": row.url, "enabled": row.enabled,
                 "created_at": row.created_at, "disabled_at": row.disabled_at}
                for row in rows
            ]

    async def disable_webhook_endpoint(self, tenant_id: str, endpoint_id: str) -> bool:
        """Disable only an endpoint owned by the authenticated tenant."""
        async with self.database.sessions() as session:
            async with session.begin():
                row = await session.scalar(select(MerchantWebhookEndpointRow).where(
                    MerchantWebhookEndpointRow.id == endpoint_id,
                    MerchantWebhookEndpointRow.tenant_id == tenant_id,
                ))
                if row is None or not row.enabled:
                    return False
                now = datetime.now(UTC)
                row.enabled = False
                row.disabled_at = now
                await session.execute(
                    update(MerchantWebhookDeliveryRow)
                    .where(
                        MerchantWebhookDeliveryRow.endpoint_id == endpoint_id,
                        MerchantWebhookDeliveryRow.status.in_(("pending", "retry")),
                    )
                    .values(
                        status="cancelled",
                        last_error_code="endpoint_disabled",
                        updated_at=now,
                    )
                )
                return True

    @staticmethod
    async def _enqueue_merchant_webhook_deliveries(
        session, payment_row: PaymentRow, previous_status: str, new_status: str
    ) -> None:
        """Persist one immutable status event per active tenant endpoint."""
        endpoints = (await session.scalars(select(MerchantWebhookEndpointRow).where(
            MerchantWebhookEndpointRow.tenant_id == payment_row.tenant_id,
            MerchantWebhookEndpointRow.enabled.is_(True),
        ))).all()
        if not endpoints:
            return
        event_id = str(uuid4())
        created_at = datetime.now(UTC)
        payload = json.dumps({
            "id": event_id,
            "type": "payment.status_changed",
            "created_at": created_at.isoformat(),
            "data": {
                "payment_id": payment_row.id,
                "amount_minor": payment_row.amount_minor,
                "currency": payment_row.currency,
                "reference": payment_row.reference,
                "provider": payment_row.provider,
                "provider_reference": payment_row.provider_reference,
                "previous_status": previous_status,
                "status": new_status,
            },
        }, sort_keys=True, separators=(",", ":"))
        for endpoint in endpoints:
            session.add(MerchantWebhookDeliveryRow(
                id=str(uuid4()), endpoint_id=endpoint.id,
                tenant_id=payment_row.tenant_id, payment_id=payment_row.id,
                event_id=event_id, event_type="payment.status_changed",
                payload=payload, status="pending", available_at=created_at,
            ))

    async def claim_next_webhook_delivery(self) -> dict[str, object] | None:
        """Claim one due delivery and decrypt its endpoint secret for signing."""
        now = datetime.now(UTC)
        async with self.database.sessions() as session:
            async with session.begin():
                next_id = (select(MerchantWebhookDeliveryRow.id)
                    .join(MerchantWebhookEndpointRow,
                          MerchantWebhookEndpointRow.id == MerchantWebhookDeliveryRow.endpoint_id)
                    .where(
                        MerchantWebhookDeliveryRow.status.in_(("pending", "retry")),
                        MerchantWebhookDeliveryRow.available_at <= now,
                        MerchantWebhookEndpointRow.enabled.is_(True),
                    )
                    .order_by(MerchantWebhookDeliveryRow.created_at)
                    .limit(1).scalar_subquery())
                result = await session.execute(update(MerchantWebhookDeliveryRow)
                    .where(
                        MerchantWebhookDeliveryRow.id == next_id,
                        MerchantWebhookDeliveryRow.status.in_(("pending", "retry")),
                    )
                    .values(status="processing", attempts=MerchantWebhookDeliveryRow.attempts + 1,
                            locked_at=now, updated_at=now)
                    .returning(MerchantWebhookDeliveryRow.id))
                delivery_id = result.scalar_one_or_none()
                if delivery_id is None:
                    return None
                delivery = await session.get(MerchantWebhookDeliveryRow, delivery_id)
                endpoint = await session.get(MerchantWebhookEndpointRow, delivery.endpoint_id)
                previous_attempt = await session.scalar(
                    select(func.max(MerchantWebhookAttemptRow.attempt_number)).where(
                        MerchantWebhookAttemptRow.delivery_id == delivery.id
                    )
                )
                session.add(MerchantWebhookAttemptRow(
                    id=str(uuid4()), tenant_id=delivery.tenant_id,
                    delivery_id=delivery.id, attempt_number=int(previous_attempt or 0) + 1,
                    outcome="processing", started_at=now,
                ))
                if endpoint is None or not endpoint.enabled:
                    delivery.status = "dead_letter"
                    delivery.locked_at = None
                    attempt = await session.scalar(
                        select(MerchantWebhookAttemptRow).where(
                            MerchantWebhookAttemptRow.delivery_id == delivery.id,
                            MerchantWebhookAttemptRow.outcome == "processing",
                        ).order_by(MerchantWebhookAttemptRow.attempt_number.desc()).limit(1)
                    )
                    if attempt is not None:
                        attempt.outcome = "dead_letter"
                        attempt.error_code = "endpoint_disabled"
                        attempt.finished_at = now
                    return None
                return {
                    "id": delivery.id, "endpoint_id": endpoint.id, "url": endpoint.url,
                    "secret": self.webhook_secret_cipher.decrypt(endpoint.secret_encrypted),
                    "event_id": delivery.event_id, "event_type": delivery.event_type,
                    "payload": delivery.payload, "attempts": delivery.attempts,
                }

    async def complete_webhook_delivery(self, delivery_id: str, response_status: int) -> None:
        async with self.database.sessions() as session:
            async with session.begin():
                row = await session.get(MerchantWebhookDeliveryRow, delivery_id)
                if row is None or row.status != "processing":
                    raise ValueError("webhook delivery is not claimed")
                row.status = "delivered"
                row.response_status = response_status
                row.locked_at = None
                row.last_error_code = None
                row.updated_at = datetime.now(UTC)
                attempt = await session.scalar(
                    select(MerchantWebhookAttemptRow).where(
                        MerchantWebhookAttemptRow.delivery_id == row.id,
                        MerchantWebhookAttemptRow.outcome == "processing",
                    ).order_by(MerchantWebhookAttemptRow.attempt_number.desc()).limit(1)
                )
                if attempt is not None:
                    attempt.outcome = "delivered"
                    attempt.response_status = response_status
                    attempt.finished_at = row.updated_at

    async def retry_webhook_delivery(
        self, delivery_id: str, error_code: str, response_status: int | None = None,
        *, permanent: bool = False,
    ) -> None:
        """Retry transient failures with bounded exponential backoff."""
        async with self.database.sessions() as session:
            async with session.begin():
                row = await session.get(MerchantWebhookDeliveryRow, delivery_id)
                if row is None or row.status != "processing":
                    raise ValueError("webhook delivery is not claimed")
                now = datetime.now(UTC)
                if permanent or row.attempts >= 12:
                    row.status = "dead_letter"
                else:
                    row.status = "retry"
                    row.available_at = now + timedelta(
                        seconds=min(3600, 2 ** min(row.attempts, 10))
                    )
                row.response_status = response_status
                row.last_error_code = error_code[:64]
                row.locked_at = None
                row.updated_at = now
                attempt = await session.scalar(
                    select(MerchantWebhookAttemptRow).where(
                        MerchantWebhookAttemptRow.delivery_id == row.id,
                        MerchantWebhookAttemptRow.outcome == "processing",
                    ).order_by(MerchantWebhookAttemptRow.attempt_number.desc()).limit(1)
                )
                if attempt is not None:
                    attempt.outcome = "dead_letter" if row.status == "dead_letter" else "retry"
                    attempt.response_status = response_status
                    attempt.error_code = error_code[:64]
                    attempt.finished_at = now

    async def disable_endpoint_for_delivery(self, delivery_id: str) -> None:
        """Disable an endpoint that explicitly reports it has been removed (HTTP 410)."""
        async with self.database.sessions() as session:
            async with session.begin():
                delivery = await session.get(MerchantWebhookDeliveryRow, delivery_id)
                if delivery is None:
                    return
                endpoint = await session.get(MerchantWebhookEndpointRow, delivery.endpoint_id)
                now = datetime.now(UTC)
                if endpoint is not None and endpoint.enabled:
                    endpoint.enabled = False
                    endpoint.disabled_at = now
                    await session.execute(
                        update(MerchantWebhookDeliveryRow)
                        .where(
                            MerchantWebhookDeliveryRow.endpoint_id == endpoint.id,
                            MerchantWebhookDeliveryRow.status.in_(("pending", "retry")),
                        )
                        .values(
                            status="cancelled",
                            last_error_code="endpoint_gone",
                            updated_at=now,
                        )
                    )
                if delivery.status == "processing":
                    delivery.status = "dead_letter"
                    delivery.last_error_code = "endpoint_gone"
                    delivery.locked_at = None
                    delivery.updated_at = now
                    attempt = await session.scalar(
                        select(MerchantWebhookAttemptRow).where(
                            MerchantWebhookAttemptRow.delivery_id == delivery.id,
                            MerchantWebhookAttemptRow.outcome == "processing",
                        ).order_by(MerchantWebhookAttemptRow.attempt_number.desc()).limit(1)
                    )
                    if attempt is not None:
                        attempt.outcome = "dead_letter"
                        attempt.response_status = 410
                        attempt.error_code = "endpoint_gone"
                        attempt.finished_at = now

    async def recover_stale_webhook_deliveries(self, stale_after_seconds: int = 60) -> int:
        """Recover expired leases without exceeding the delivery attempt limit."""
        if stale_after_seconds <= 0:
            raise ValueError("stale_after_seconds must be positive")
        now = datetime.now(UTC)
        cutoff = now - timedelta(seconds=stale_after_seconds)
        async with self.database.sessions() as session:
            async with session.begin():
                rows = (await session.scalars(
                    select(MerchantWebhookDeliveryRow).where(
                        MerchantWebhookDeliveryRow.status == "processing",
                        MerchantWebhookDeliveryRow.locked_at < cutoff,
                    ).with_for_update(skip_locked=True)
                )).all()
                for row in rows:
                    exhausted = row.attempts >= 12
                    row.status = "dead_letter" if exhausted else "retry"
                    if not exhausted:
                        row.available_at = now
                    row.locked_at = None
                    row.last_error_code = (
                        "delivery_attempt_limit" if exhausted
                        else "delivery_lease_expired"
                    )
                    row.updated_at = now
                    attempt = await session.scalar(
                        select(MerchantWebhookAttemptRow).where(
                            MerchantWebhookAttemptRow.delivery_id == row.id,
                            MerchantWebhookAttemptRow.outcome == "processing",
                        ).order_by(MerchantWebhookAttemptRow.attempt_number.desc()).limit(1)
                    )
                    if attempt is not None:
                        attempt.outcome = "dead_letter" if exhausted else "retry"
                        attempt.error_code = row.last_error_code
                        attempt.finished_at = now
                return len(rows)

    async def list_webhook_deliveries(
        self, tenant_id: str, *, endpoint_id: str | None = None,
        delivery_status: str | None = None, limit: int = 50, offset: int = 0,
    ) -> dict[str, object]:
        """Return paginated delivery metadata scoped to the authenticated tenant."""
        if not 1 <= limit <= 100 or offset < 0:
            raise ValueError("limit must be 1..100 and offset must be non-negative")
        filters = [MerchantWebhookDeliveryRow.tenant_id == tenant_id]
        if endpoint_id is not None:
            filters.append(MerchantWebhookDeliveryRow.endpoint_id == endpoint_id)
        if delivery_status is not None:
            filters.append(MerchantWebhookDeliveryRow.status == delivery_status)
        async with self.database.sessions() as session:
            total = await session.scalar(
                select(func.count()).select_from(MerchantWebhookDeliveryRow).where(*filters)
            )
            rows = (await session.scalars(
                select(MerchantWebhookDeliveryRow).where(*filters)
                .order_by(
                    MerchantWebhookDeliveryRow.created_at.desc(),
                    MerchantWebhookDeliveryRow.id,
                )
                .offset(offset).limit(limit)
            )).all()
            return {
                "items": [self._webhook_delivery_metadata(row) for row in rows],
                "total": int(total or 0), "limit": limit, "offset": offset,
            }

    async def get_webhook_delivery(
        self, tenant_id: str, delivery_id: str
    ) -> dict[str, object] | None:
        """Read one delivery without exposing payload secrets or another tenant's data."""
        async with self.database.sessions() as session:
            row = await session.scalar(select(MerchantWebhookDeliveryRow).where(
                MerchantWebhookDeliveryRow.id == delivery_id,
                MerchantWebhookDeliveryRow.tenant_id == tenant_id,
            ))
            if row is None:
                return None
            endpoint = await session.get(MerchantWebhookEndpointRow, row.endpoint_id)
            attempts = (await session.scalars(
                select(MerchantWebhookAttemptRow).where(
                    MerchantWebhookAttemptRow.delivery_id == row.id,
                    MerchantWebhookAttemptRow.tenant_id == tenant_id,
                ).order_by(MerchantWebhookAttemptRow.attempt_number)
            )).all()
            return {
                **self._webhook_delivery_metadata(row),
                "attempt_history": [{
                    "attempt_number": attempt.attempt_number,
                    "outcome": attempt.outcome,
                    "response_status": attempt.response_status,
                    "error_code": attempt.error_code,
                    "started_at": attempt.started_at,
                    "finished_at": attempt.finished_at,
                } for attempt in attempts],
                "endpoint_url": endpoint.url if endpoint else None,
                "payload": json.loads(row.payload),
            }

    @staticmethod
    def _webhook_delivery_metadata(row: MerchantWebhookDeliveryRow) -> dict[str, object]:
        return {
            "id": row.id, "endpoint_id": row.endpoint_id, "payment_id": row.payment_id,
            "event_id": row.event_id, "event_type": row.event_type, "status": row.status,
            "attempts": row.attempts, "replay_count": row.replay_count,
            "available_at": row.available_at, "response_status": row.response_status,
            "last_error_code": row.last_error_code, "created_at": row.created_at,
            "updated_at": row.updated_at,
        }

    async def replay_webhook_delivery(self, tenant_id: str, delivery_id: str) -> bool:
        """Requeue a dead-letter delivery, preserving its event ID for receiver deduplication."""
        async with self.database.sessions() as session:
            async with session.begin():
                row = await session.scalar(select(MerchantWebhookDeliveryRow).where(
                    MerchantWebhookDeliveryRow.id == delivery_id,
                    MerchantWebhookDeliveryRow.tenant_id == tenant_id,
                ).with_for_update())
                if row is None or row.status != "dead_letter":
                    return False
                endpoint = await session.scalar(select(MerchantWebhookEndpointRow).where(
                    MerchantWebhookEndpointRow.id == row.endpoint_id,
                    MerchantWebhookEndpointRow.tenant_id == tenant_id,
                ))
                if endpoint is None or not endpoint.enabled:
                    return False
                row.status = "pending"
                row.attempts = 0
                row.replay_count += 1
                row.available_at = datetime.now(UTC)
                row.locked_at = None
                row.response_status = None
                row.last_error_code = None
                row.updated_at = datetime.now(UTC)
                return True

    async def reconcile_settlement(
        self,
        tenant_id: str,
        provider: str,
        line: SettlementLine,
    ) -> tuple[str, SettlementStatus, str | None, bool]:
        """Match one imported statement row without treating it as a payment command."""
        if not provider or len(provider) > 64:
            raise ValueError("provider name must contain 1 to 64 characters")
        payload_hash = line.fingerprint(provider)
        try:
            async with self.database.sessions() as session:
                async with session.begin():
                    existing = await session.scalar(
                        select(SettlementRecordRow).where(
                            SettlementRecordRow.tenant_id == tenant_id,
                            SettlementRecordRow.provider == provider,
                            SettlementRecordRow.provider_reference
                            == line.provider_reference,
                        )
                    )
                    if existing is not None:
                        if existing.payload_hash != payload_hash:
                            raise SettlementConflict(
                                "settlement reference was reused with different statement data"
                            )
                        return (
                            existing.id,
                            SettlementStatus(existing.status),
                            existing.payment_id,
                            False,
                        )

                    payment = await session.scalar(
                        select(PaymentRow).where(
                            PaymentRow.tenant_id == tenant_id,
                            PaymentRow.provider == provider,
                            PaymentRow.provider_reference == line.provider_reference,
                        )
                    )
                    if payment is None:
                        status = SettlementStatus.UNMATCHED
                        payment_id = None
                    elif (
                        payment.amount_minor != line.amount_minor
                        or payment.currency != line.currency
                    ):
                        status = SettlementStatus.MISMATCH
                        payment_id = payment.id
                    elif payment.status != PaymentStatus.SUCCEEDED.value:
                        status = SettlementStatus.PENDING
                        payment_id = payment.id
                    else:
                        status = SettlementStatus.MATCHED
                        payment_id = payment.id

                    record_id = str(uuid4())
                    session.add(
                        SettlementRecordRow(
                            id=record_id,
                            tenant_id=tenant_id,
                            provider=provider,
                            provider_reference=line.provider_reference,
                            amount_minor=line.amount_minor,
                            currency=line.currency,
                            settled_at=line.settled_at,
                            source_reference=line.source_reference,
                            payload_hash=payload_hash,
                            status=status.value,
                            payment_id=payment_id,
                        )
                    )
                    await session.flush()
                    return record_id, status, payment_id, True
        except IntegrityError:
            async with self.database.sessions() as session:
                existing = await session.scalar(
                    select(SettlementRecordRow).where(
                        SettlementRecordRow.tenant_id == tenant_id,
                        SettlementRecordRow.provider == provider,
                        SettlementRecordRow.provider_reference
                        == line.provider_reference,
                    )
                )
                if existing is None:
                    raise
                if existing.payload_hash != payload_hash:
                    raise SettlementConflict(
                        "settlement reference was reused with different statement data"
                    ) from None
                return (
                    existing.id,
                    SettlementStatus(existing.status),
                    existing.payment_id,
                    False,
                )

    async def create_ledger_account(
        self,
        code: str,
        name: str,
        currency: str,
        normal_side: EntrySide,
        tenant_id: str = "local",
    ) -> None:
        if not code or len(code) > 64 or not name or len(name) > 128:
            raise ValueError("ledger account code and name are required")
        if (
            not currency.isascii()
            or len(currency) != 3
            or not currency.isalpha()
            or not currency.isupper()
        ):
            raise ValueError("ledger account currency must be uppercase ISO code")
        async with self.database.sessions() as session:
            async with session.begin():
                existing = await session.get(LedgerAccountRow, (tenant_id, code))
                if existing is not None:
                    if (
                        existing.name != name
                        or existing.currency != currency
                        or existing.normal_side != normal_side.value
                    ):
                        raise ValueError("ledger account already exists with different details")
                    return
                session.add(
                    LedgerAccountRow(
                        tenant_id=tenant_id,
                        code=code,
                        name=name,
                        currency=currency,
                        normal_side=normal_side.value,
                    )
                )

    async def post_journal(
        self, journal: Journal, tenant_id: str = "local"
    ) -> tuple[str, bool]:
        """Post a balanced journal once, using its reference as an idempotency key."""
        request_hash = journal.fingerprint()
        try:
            async with self.database.sessions() as session:
                async with session.begin():
                    existing = await session.scalar(
                        select(LedgerTransactionRow).where(
                            LedgerTransactionRow.tenant_id == tenant_id,
                            LedgerTransactionRow.reference == journal.reference
                        )
                    )
                    if existing is not None:
                        if existing.request_hash != request_hash:
                            raise ValueError(
                                "journal reference was already used with different entries"
                            )
                        return existing.id, False

                    for line in journal.lines:
                        account = await session.get(
                            LedgerAccountRow, (tenant_id, line.account_code)
                        )
                        if account is None:
                            raise ValueError(
                                f"ledger account does not exist: {line.account_code}"
                            )
                        if account.currency != journal.currency:
                            raise ValueError(
                                f"ledger account currency mismatch: {line.account_code}"
                            )

                    transaction_id = str(uuid4())
                    session.add(
                        LedgerTransactionRow(
                            id=transaction_id,
                            tenant_id=tenant_id,
                            reference=journal.reference,
                            request_hash=request_hash,
                            currency=journal.currency,
                            description=journal.description,
                        )
                    )
                    await session.flush()
                    for line in journal.lines:
                        session.add(
                            LedgerEntryRow(
                                id=str(uuid4()),
                                tenant_id=tenant_id,
                                transaction_id=transaction_id,
                                account_code=line.account_code,
                                side=line.side.value,
                                amount_minor=line.amount_minor,
                            )
                        )
                    await session.flush()
                    return transaction_id, True
        except IntegrityError:
            async with self.database.sessions() as session:
                existing = await session.scalar(
                    select(LedgerTransactionRow).where(
                        LedgerTransactionRow.tenant_id == tenant_id,
                        LedgerTransactionRow.reference == journal.reference,
                    )
                )
                if existing is None:
                    raise
                if existing.request_hash != request_hash:
                    raise ValueError(
                        "journal reference was already used with different entries"
                    ) from None
                return existing.id, False

    async def account_balance(
        self, account_code: str, tenant_id: str = "local"
    ) -> int:
        async with self.database.sessions() as session:
            account = await session.get(LedgerAccountRow, (tenant_id, account_code))
            if account is None:
                raise KeyError(f"ledger account not found: {account_code}")
            debit_total = await session.scalar(
                select(func.coalesce(func.sum(LedgerEntryRow.amount_minor), 0)).where(
                    LedgerEntryRow.tenant_id == tenant_id,
                    LedgerEntryRow.account_code == account_code,
                    LedgerEntryRow.side == EntrySide.DEBIT.value,
                )
            )
            credit_total = await session.scalar(
                select(func.coalesce(func.sum(LedgerEntryRow.amount_minor), 0)).where(
                    LedgerEntryRow.tenant_id == tenant_id,
                    LedgerEntryRow.account_code == account_code,
                    LedgerEntryRow.side == EntrySide.CREDIT.value,
                )
            )
            if account.normal_side == EntrySide.DEBIT.value:
                return int(debit_total) - int(credit_total)
            return int(credit_total) - int(debit_total)

    async def list_pending_provider_payments(
        self, provider: str, limit: int = 100
    ) -> list[Payment]:
        """List non-final payments with provider references for status reconciliation."""
        if limit < 1 or limit > 500:
            raise ValueError("reconciliation limit must be between 1 and 500")
        async with self.database.sessions() as session:
            rows = (
                await session.scalars(
                    select(PaymentRow)
                    .where(
                        PaymentRow.provider == provider,
                        PaymentRow.provider_reference.is_not(None),
                        PaymentRow.status.in_(
                            (PaymentStatus.PENDING.value, PaymentStatus.PROCESSING.value)
                        ),
                    )
                    .order_by(PaymentRow.updated_at)
                    .limit(limit)
                )
            ).all()
            return [self._to_domain(row) for row in rows]

    async def get_by_provider_reference(
        self, provider: str, provider_reference: str
    ) -> Payment | None:
        """Resolve a provider callback to one payment without crossing provider boundaries."""
        async with self.database.sessions() as session:
            rows = (
                await session.scalars(
                    select(PaymentRow)
                    .where(
                        PaymentRow.provider == provider,
                        PaymentRow.provider_reference == provider_reference,
                    )
                    .limit(2)
                )
            ).all()
            if len(rows) > 1:
                raise RuntimeError("provider reference is ambiguous across tenants")
            return self._to_domain(rows[0]) if rows else None

    async def get(
        self, payment_id: str, tenant_id: str = "local"
    ) -> Payment | None:
        async with self.database.sessions() as session:
            row = await session.scalar(
                select(PaymentRow).where(
                    PaymentRow.id == payment_id,
                    PaymentRow.tenant_id == tenant_id,
                )
            )
            return self._to_domain(row) if row is not None else None

    async def authenticate_api_key(self, api_key: str) -> str | None:
        if not api_key:
            return None
        key_hash = hashlib.sha256(api_key.encode("utf-8")).hexdigest()
        prefix = api_key[:24]
        async with self.database.sessions() as session:
            credentials = (
                await session.scalars(
                    select(ApiCredentialRow).where(
                        ApiCredentialRow.key_prefix == prefix,
                        ApiCredentialRow.revoked_at.is_(None),
                    )
                )
            ).all()
            for credential in credentials:
                if hmac.compare_digest(credential.key_hash, key_hash):
                    tenant = await session.get(TenantRow, credential.tenant_id)
                    if tenant is not None and tenant.status == "active":
                        return tenant.id
        return None


    async def revoke_api_key(self, tenant_id: str, key_prefix: str) -> bool:
        """Revoke one credential belonging to the specified tenant."""
        async with self.database.sessions() as session:
            async with session.begin():
                credential = await session.scalar(
                    select(ApiCredentialRow).where(
                        ApiCredentialRow.tenant_id == tenant_id,
                        ApiCredentialRow.key_prefix == key_prefix,
                        ApiCredentialRow.revoked_at.is_(None),
                    )
                )
                if credential is None:
                    return False
                credential.revoked_at = datetime.now(UTC)
                session.add(
                    ApiCredentialEventRow(
                        id=str(uuid4()),
                        tenant_id=tenant_id,
                        credential_id=credential.id,
                        action="revoked",
                        actor="admin-cli",
                        reason="Credential revoked via administrative CLI",
                    )
                )
                return True

    async def create_tenant(self, name: str) -> tuple[str, str]:
        if not name.strip() or len(name) > 128:
            raise ValueError("tenant name must contain 1 to 128 characters")
        tenant_id = str(uuid4())
        api_key = "fp_test_" + secrets.token_urlsafe(32)
        key_hash = hashlib.sha256(api_key.encode("utf-8")).hexdigest()
        async with self.database.sessions() as session:
            async with session.begin():
                session.add(TenantRow(id=tenant_id, name=name.strip()))
                await session.flush()
                session.add(
                    ApiCredentialRow(
                        id=str(uuid4()),
                        tenant_id=tenant_id,
                        key_prefix=api_key[:24],
                        key_hash=key_hash,
                        label="Initial API key",
                    )
                )
        return tenant_id, api_key

    async def set_tenant_status(
        self,
        tenant_id: str,
        new_status: str,
        actor: str,
        reason: str,
    ) -> bool:
        """Change tenant access state and append an audit event atomically."""
        if new_status not in {"active", "suspended"}:
            raise ValueError("tenant status must be active or suspended")
        if not actor.strip() or len(actor) > 128:
            raise ValueError("audit actor must contain 1 to 128 characters")
        if not reason.strip() or len(reason) > 256:
            raise ValueError("audit reason must contain 1 to 256 characters")
        async with self.database.sessions() as session:
            async with session.begin():
                tenant = await session.scalar(
                    select(TenantRow)
                    .where(TenantRow.id == tenant_id)
                    .with_for_update()
                )
                if tenant is None:
                    raise KeyError("tenant not found")
                if tenant.status == new_status:
                    return False
                previous_status = tenant.status
                tenant.status = new_status
                session.add(
                    TenantStatusEventRow(
                        id=str(uuid4()),
                        tenant_id=tenant_id,
                        previous_status=previous_status,
                        new_status=new_status,
                        actor=actor.strip(),
                        reason=reason.strip(),
                    )
                )
                return True

    async def tenant_status_snapshot(
        self, tenant_id: str, limit: int = 20
    ) -> dict[str, object]:
        """Return current tenant status and its most recent audit events."""
        if limit < 1 or limit > 100:
            raise ValueError("history limit must be between 1 and 100")
        async with self.database.sessions() as session:
            tenant = await session.get(TenantRow, tenant_id)
            if tenant is None:
                raise KeyError("tenant not found")
            events = (
                await session.scalars(
                    select(TenantStatusEventRow)
                    .where(TenantStatusEventRow.tenant_id == tenant_id)
                    .order_by(TenantStatusEventRow.changed_at.desc())
                    .limit(limit)
                )
            ).all()
            return {
                "tenant_id": tenant.id,
                "name": tenant.name,
                "status": tenant.status,
                "history": [
                    {
                        "previous_status": event.previous_status,
                        "new_status": event.new_status,
                        "actor": event.actor,
                        "reason": event.reason,
                        "changed_at": event.changed_at,
                    }
                    for event in events
                ],
            }

    async def create_api_key(self, tenant_id: str, label: str) -> str:
        """Issue a new one-time-display credential for an existing active tenant."""
        if not label.strip() or len(label) > 64:
            raise ValueError("API key label must contain 1 to 64 characters")
        api_key = "fp_test_" + secrets.token_urlsafe(32)
        key_hash = hashlib.sha256(api_key.encode("utf-8")).hexdigest()
        async with self.database.sessions() as session:
            async with session.begin():
                tenant = await session.get(TenantRow, tenant_id)
                if tenant is None:
                    raise KeyError("tenant not found")
                if tenant.status != "active":
                    raise ValueError("cannot issue an API key for an inactive tenant")
                session.add(
                    ApiCredentialRow(
                        id=str(uuid4()),
                        tenant_id=tenant_id,
                        key_prefix=api_key[:24],
                        key_hash=key_hash,
                        label=label.strip(),
                    )
                )
        return api_key


    async def issue_api_key_with_audit(
        self, tenant_id: str, label: str, actor: str, reason: str
    ) -> str:
        """Issue a credential and record its operator audit event atomically."""
        if not label.strip() or len(label) > 64:
            raise ValueError("API key label must contain 1 to 64 characters")
        if not actor.strip() or len(actor) > 128:
            raise ValueError("audit actor must contain 1 to 128 characters")
        if not reason.strip() or len(reason) > 256:
            raise ValueError("audit reason must contain 1 to 256 characters")
        api_key = "fp_test_" + secrets.token_urlsafe(32)
        credential_id = str(uuid4())
        key_hash = hashlib.sha256(api_key.encode("utf-8")).hexdigest()
        async with self.database.sessions() as session:
            async with session.begin():
                tenant = await session.scalar(
                    select(TenantRow).where(TenantRow.id == tenant_id).with_for_update()
                )
                if tenant is None:
                    raise KeyError("tenant not found")
                if tenant.status != "active":
                    raise ValueError("cannot issue an API key for an inactive tenant")
                session.add(
                    ApiCredentialRow(
                        id=credential_id,
                        tenant_id=tenant_id,
                        key_prefix=api_key[:24],
                        key_hash=key_hash,
                        label=label.strip(),
                    )
                )
                session.add(
                    ApiCredentialEventRow(
                        id=str(uuid4()),
                        tenant_id=tenant_id,
                        credential_id=credential_id,
                        action="issued",
                        actor=actor.strip(),
                        reason=reason.strip(),
                    )
                )
        return api_key

    async def rotate_api_key(
        self, tenant_id: str, current_api_key: str, label: str
    ) -> str:
        """Atomically revoke the presented key and issue its replacement."""
        if not label.strip() or len(label) > 64:
            raise ValueError("API key label must contain 1 to 64 characters")
        if not current_api_key:
            raise ValueError("current API key is required")
        current_hash = hashlib.sha256(current_api_key.encode("utf-8")).hexdigest()
        current_prefix = current_api_key[:24]
        replacement = "fp_test_" + secrets.token_urlsafe(32)
        replacement_hash = hashlib.sha256(replacement.encode("utf-8")).hexdigest()
        async with self.database.sessions() as session:
            async with session.begin():
                tenant = await session.scalar(
                    select(TenantRow)
                    .where(TenantRow.id == tenant_id)
                    .with_for_update()
                )
                if tenant is None:
                    raise KeyError("tenant not found")
                if tenant.status != "active":
                    raise ValueError("cannot rotate an API key for an inactive tenant")
                credential = await session.scalar(
                    select(ApiCredentialRow)
                    .where(
                        ApiCredentialRow.tenant_id == tenant_id,
                        ApiCredentialRow.key_prefix == current_prefix,
                        ApiCredentialRow.key_hash == current_hash,
                        ApiCredentialRow.revoked_at.is_(None),
                    )
                    .with_for_update()
                )
                if credential is None:
                    raise ValueError("current API key is no longer active")
                credential.revoked_at = datetime.now(UTC)
                session.add(
                    ApiCredentialEventRow(
                        id=str(uuid4()),
                        tenant_id=tenant_id,
                        credential_id=credential.id,
                        action="rotated",
                        actor=f"api_key:{current_prefix}",
                        reason="Credential rotated via authenticated API request",
                    )
                )
                session.add(
                    ApiCredentialRow(
                        id=str(uuid4()),
                        tenant_id=tenant_id,
                        key_prefix=replacement[:24],
                        key_hash=replacement_hash,
                        label=label.strip(),
                    )
                )
        return replacement

    async def list_api_keys(
        self, tenant_id: str, current_api_key: str | None, limit: int = 100
    ) -> list[dict[str, object]]:
        """List safe credential metadata for the authenticated tenant only."""
        if limit < 1 or limit > 100:
            raise ValueError("API key list limit must be between 1 and 100")
        current_hash = (
            hashlib.sha256(current_api_key.encode("utf-8")).hexdigest()
            if current_api_key is not None
            else None
        )
        async with self.database.sessions() as session:
            tenant = await session.get(TenantRow, tenant_id)
            if tenant is None:
                raise KeyError("tenant not found")
            credentials = (
                await session.scalars(
                    select(ApiCredentialRow)
                    .where(ApiCredentialRow.tenant_id == tenant_id)
                    .order_by(ApiCredentialRow.created_at.desc())
                    .limit(limit)
                )
            ).all()
            return [
                {
                    "id": credential.id,
                    "key_prefix": credential.key_prefix,
                    "label": credential.label,
                    "created_at": credential.created_at,
                    "revoked_at": credential.revoked_at,
                    "is_current": (
                        hmac.compare_digest(credential.key_hash, current_hash)
                        if current_hash is not None
                        else None
                    ),
                }
                for credential in credentials
            ]

    async def revoke_api_key_by_id(
        self,
        tenant_id: str,
        credential_id: str,
        current_api_key: str | None,
        actor: str,
        reason: str,
    ) -> bool:
        """Revoke another tenant credential and append an immutable audit event."""
        if not actor.strip() or len(actor) > 128:
            raise ValueError("audit actor must contain 1 to 128 characters")
        if not reason.strip() or len(reason) > 256:
            raise ValueError("audit reason must contain 1 to 256 characters")
        current_hash = (
            hashlib.sha256(current_api_key.encode("utf-8")).hexdigest()
            if current_api_key is not None
            else None
        )
        async with self.database.sessions() as session:
            async with session.begin():
                credential = await session.scalar(
                    select(ApiCredentialRow)
                    .where(
                        ApiCredentialRow.id == credential_id,
                        ApiCredentialRow.tenant_id == tenant_id,
                    )
                    .with_for_update()
                )
                if credential is None:
                    return False
                if current_hash is not None and hmac.compare_digest(
                    credential.key_hash, current_hash
                ):
                    raise ValueError(
                        "cannot revoke the credential used for this request; use rotation"
                    )
                if credential.revoked_at is not None:
                    raise ValueError("API key is already revoked")
                credential.revoked_at = datetime.now(UTC)
                session.add(
                    ApiCredentialEventRow(
                        id=str(uuid4()),
                        tenant_id=tenant_id,
                        credential_id=credential.id,
                        action="revoked",
                        actor=actor.strip(),
                        reason=reason.strip(),
                    )
                )
                return True

    async def api_key_audit_history(
        self, tenant_id: str, limit: int = 100
    ) -> list[dict[str, object]]:
        """Return credential lifecycle events without exposing credential material."""
        if limit < 1 or limit > 100:
            raise ValueError("API key audit limit must be between 1 and 100")
        async with self.database.sessions() as session:
            tenant = await session.get(TenantRow, tenant_id)
            if tenant is None:
                raise KeyError("tenant not found")
            events = (
                await session.scalars(
                    select(ApiCredentialEventRow)
                    .where(ApiCredentialEventRow.tenant_id == tenant_id)
                    .order_by(ApiCredentialEventRow.occurred_at.desc())
                    .limit(limit)
                )
            ).all()
            return [
                {
                    "id": event.id,
                    "credential_id": event.credential_id,
                    "action": event.action,
                    "actor": event.actor,
                    "reason": event.reason,
                    "occurred_at": event.occurred_at,
                }
                for event in events
            ]
