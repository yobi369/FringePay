# FringePay

**Provider-independent payment orchestration for African applications.**

FringePay provides one API and operational layer for applications and merchants integrating with multiple authorized payment providers. Providers execute the regulated payment rails; FringePay manages payment orchestration, transaction state, idempotency, webhooks, ledgering, reconciliation, and operational controls.

> **Current release status: sandbox-only engineering release candidate.** A Daraja STK Push sandbox adapter is implemented, but no live provider endpoint or live-money processing is enabled. The API reserves payments and queues durable dispatch work; the separate worker is the only component that calls a provider adapter.

## Product direction

Start in Kenya with M-Pesa through an approved Daraja integration, then expand to additional authorized payment providers and markets. FringePay is an orchestration platform, not a replacement for Safaricom's payment network, a bank, or a wallet issuer.

## Implemented foundation

- FastAPI payment creation and retrieval endpoints.
- Deterministic sandbox adapter and Daraja STK Push sandbox adapter; no live payment rail is called.
- Daraja OAuth, STK Push initiation, callback-token validation, authenticated status query, and worker-side polling of unresolved checkouts.
- SQLAlchemy 2 async persistence and Alembic migrations.
- PostgreSQL support and SQLite local development support.
- Tenant-scoped API credentials stored as SHA-256 hashes, revocation, and tenant-isolated payment reads.
- Optional Fernet encryption for stored customer phone numbers; production requires a PII encryption key.
- Durable tenant-scoped idempotency with payload-conflict detection.
- Transactional provider-dispatch outbox with atomic claims, bounded exponential retries, dead-letter handling, and expired-lease recovery.
- Separate worker command for dispatching outbox events through the selected sandbox provider adapter.
- Payment lifecycle transition validation.
- Double-entry journal validation and tenant-scoped persistence with idempotent journal references and derived account balances.
- Tenant-scoped settlement matching with duplicate detection and matched, pending, unmatched, and mismatch outcomes.
- Timestamped HMAC-SHA256 verification and replay protection for sandbox callbacks.
- Strict integer validation for monetary minor units.

## Important implementation boundary

The payment creation endpoint reserves a payment and outbox event in one database transaction, then returns HTTP 202 Accepted. It does not call the provider inside the HTTP request. The worker claims the outbox event and dispatches it. A repeated request with the same tenant, idempotency key, and payload returns the existing payment; reusing the key with a different payload returns HTTP 409.

A provider timeout is an unknown outcome, not proof that a charge failed. Provider adapters must use the stable FringePay payment ID as their provider-side idempotency/correlation reference wherever supported. The ledger is currently a separate journal subsystem: payment status changes do not automatically post ledger entries, and a provider callback is not settlement evidence.

## Architecture

    Client applications
            |
            v
    FringePay API ---- Authentication / tenant boundary
            |
            v
    Payment reservation + idempotency
            |
            v
    Transactional provider outbox
            |
            v
    Background worker
            |
            v
    Provider adapter contract
      |             |              |
      v             v              v
    Sandbox       Daraja*       Other providers*
            |
            v
    Verified callbacks / ledger / reconciliation / audit

*Provider integrations require approved credentials, contracts, and compliance review.*

## Technology

- Python 3.11+
- FastAPI, Pydantic, SQLAlchemy 2 async
- PostgreSQL (production target); SQLite (local default)
- Alembic migrations
- Pytest, Ruff, GitHub Actions
- Docker Compose for local PostgreSQL

## Local development

    python -m venv .venv
    source .venv/bin/activate
    python -m pip install -e ".[dev]"
    cp .env.example .env
    uvicorn fringepay.main:app --reload

By default, running the API directly uses local SQLite at ./fringepay.db and creates a fresh development schema automatically. For the full local PostgreSQL + API + worker stack, use:

    docker compose up --build -d

Compose injects the internal PostgreSQL connection URL into both API and worker. If you run the Python app directly on your host against the Compose database, set FRINGEPAY_DATABASE_URL to:

    postgresql+asyncpg://fringepay:localdev_only_change_me@localhost:5432/fringepay

Apply versioned migrations before running a deployment that does not auto-create tables:

    alembic upgrade head

The local compose password is for development only. Replace it and use managed secrets for any shared environment. Local development seeds a tenant and the local-only key local-development-key. For a deployed environment, apply migrations and run `fringepay-admin create-tenant --name "Merchant Name"`; the random API key is displayed once and must be stored in a secret manager. Issue a replacement key before revoking the old one with `fringepay-admin create-api-key --tenant-id TENANT_ID --label "rotation-2026-11"`. Update the merchant integration, verify it works, then revoke the old credential with `fringepay-admin revoke-api-key --tenant-id TENANT_ID --key-prefix OLD_KEY_PREFIX`. The create command prints the new key prefix for future revocation; the full key cannot be retrieved later. Suspend a merchant with `fringepay-admin suspend-tenant --tenant-id TENANT_ID --actor OPERATOR_ID --reason "reason"`, inspect the status history with `fringepay-admin tenant-status --tenant-id TENANT_ID`, and reactivate with `fringepay-admin activate-tenant --tenant-id TENANT_ID --actor OPERATOR_ID --reason "reason"`. Suspension disables all of that tenant's API keys for new API requests; it does not cancel already accepted payments or automatically alter their outbox events. Reactivation makes any still-unrevoked keys usable again. The preferred control-plane configuration is `FRINGEPAY_OPERATOR_API_TOKENS`, a JSON object mapping each operator ID to a unique random token of at least 32 characters. Each authenticated identity is recorded in credential audit events. The older `FRINGEPAY_OPERATOR_API_TOKEN` remains supported for migration and is recorded as `operator-token`; remove it after all operators have individual tokens.

Compose starts the API and worker as separate services. The worker uses the selected provider adapter: the deterministic sandbox by default, or Daraja sandbox when FRINGEPAY_DEFAULT_PROVIDER=daraja and its sandbox credentials are configured.

## API

- GET /health — process health only; it does not prove database/provider readiness.
- GET /ready — checks connectivity to the configured database.
- GET /v1/status — confirms sandbox-only mode.
- POST /v1/payments — reserve a payment and queue dispatch; returns HTTP 202. Requires X-API-Key and Idempotency-Key headers plus JSON body with amount_minor, currency, and reference. Daraja requests also require phone_number.
- GET /v1/payments — list the authenticated tenant's payments with bounded limit/offset pagination and optional status filtering; requires X-API-Key.
- GET /v1/api-keys — list the authenticated tenant's credential metadata (prefix, label, creation/revocation timestamps, current-key flag); secret material and hashes are never returned.
- POST /v1/api-keys/rotate — atomically replace the credential used for the request; the new secret is returned once.
- POST /v1/api-keys/{credential_id}/revoke — revoke another credential belonging to the authenticated tenant; requires a non-empty reason and records an audit event. The active request credential cannot revoke itself.
- GET /v1/api-keys/audit — retrieve tenant-scoped key rotation and revocation audit history.
- GET /v1/operator/tenants/{tenant_id}/api-keys — operator-only listing of safe credential metadata; never returns key secrets or hashes.\n- GET /v1/operator/tenants/{tenant_id}/api-keys/audit — operator-only, tenant-scoped credential lifecycle audit history.\n- GET /v1/operator/tenants/{tenant_id}/api-keys — operator-only listing of safe credential metadata; never returns key secrets or hashes.
- GET /v1/operator/tenants/{tenant_id}/api-keys/audit — operator-only, tenant-scoped credential lifecycle audit history.
- Operator endpoints accept individually assigned `X-Operator-Token` values configured by `FRINGEPAY_OPERATOR_API_TOKENS`; the authenticated operator ID is recorded in the audit trail. The legacy single-token setting remains temporarily supported as `operator-token`.
- POST /v1/operator/tenants/{tenant_id}/api-keys — issue a tenant credential using the separate `X-Operator-Token` control-plane credential; requires `label` and an audit `reason`, returns the secret once, and records issuance atomically.
- POST /v1/operator/tenants/{tenant_id}/api-keys/{credential_id}/revoke — revoke a tenant credential through the same operator-only control plane; requires an audit `reason` and records the operator action.
- POST/GET/DELETE /v1/webhook-endpoints — manage tenant-scoped outbound webhook endpoints; the signing secret is displayed once at creation.

See [Outbound webhook delivery](docs/api/outbound-webhooks.md) for payloads, signature verification, retries, and delivery semantics.
- GET /v1/payments/{payment_id} — retrieve a persisted payment; requires X-API-Key.
- POST /v1/webhooks/sandbox — accept a signed sandbox status callback; requires X-Provider-Event-Id and X-FringePay-Signature, not the client API key.
- POST /v1/webhooks/daraja — receive a Daraja callback; requires the shared token in the callback URL, then verifies status using Daraja query credentials.

Example request:

    curl -i -X POST http://127.0.0.1:8000/v1/payments       -H "Content-Type: application/json"       -H "X-API-Key: local-development-key"       -H "Idempotency-Key: local-order-001"       -d '{"amount_minor":1250,"currency":"KES","reference":"order-001"}'

For KES, amount_minor is cents: KSh 10.50 is represented as 1050. A 202 response means the payment was accepted for asynchronous processing, not that the provider accepted or settled it.

The sandbox webhook secret is configured with FRINGEPAY_SANDBOX_WEBHOOK_SECRET. The signature header format is t=<unix_timestamp>,v1=<hex_hmac_sha256>, calculated over the timestamp, a dot, and the exact raw request body. The default timestamp tolerance is 300 seconds. This generic scheme is a sandbox contract, not a claim of compatibility with any specific provider signature.

## Launch milestones

See docs/launch/kenya-mvp-plan.md for the release stages and payment safety invariants, docs/integrations/daraja-sandbox.md for local Daraja setup, docs/integrations/hosted-daraja-sandbox.md for the GitHub-hosted sandbox end-to-end check, and docs/deployment/docker-runbook.md for container deployment and operations.

## Safety and scope

FringePay is not a bank, wallet issuer, payment scheme, or substitute for provider authorization. A sandbox success result is not evidence of settlement or movement of customer funds. Live processing must remain disabled until provider approval, legal/regulatory assessment, security review, reconciliation, operational controls, and applicable licensing obligations are addressed.

## Quality checks

    ruff check .
    pytest

Never commit credentials, private keys, production customer data, or real payment secrets.

## License

License selection is intentionally pending until the owner confirms the intended distribution and commercial model.


### Operator credential issuance

Configure `FRINGEPAY_OPERATOR_API_TOKEN` as a high-entropy secret in the deployment secret manager. This credential is separate from merchant `X-API-Key` values. The operator issuance endpoint fails closed with HTTP 503 when it is not configured and returns HTTP 401 for missing or incorrect tokens. Issuance and its audit event are committed in one database transaction; the plaintext API key is returned only in the issuance response. Never expose the operator token to merchant applications or commit it to source control.
