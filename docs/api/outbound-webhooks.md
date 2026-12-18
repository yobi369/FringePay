# Merchant outbound webhooks

FringePay sends signed HTTP notifications to merchant endpoints when a payment changes status.

## Register an endpoint

All endpoint-management requests require the tenant API key in `X-API-Key`.

```http
POST /v1/webhook-endpoints
X-API-Key: fp_test_your_tenant_key
Content-Type: application/json

{"url":"https://merchant.example.com/fringepay/events"}
```

The response includes a generated `secret`. Store it securely: it is shown only when the endpoint is created and is never returned by list operations.

Only HTTPS URLs on the default port are accepted. Credentials, fragments, local hostnames, IP literals, and hostnames resolving to non-public IP addresses are rejected. Redirects are not followed. Production deployments must also apply outbound network egress controls; DNS checks alone cannot completely eliminate DNS-rebinding races.

## Manage endpoints

- `GET /v1/webhook-endpoints` lists the authenticated tenant's endpoints without secrets.
- `DELETE /v1/webhook-endpoints/{endpoint_id}` disables an endpoint. Delivery history is retained.

Endpoint IDs are tenant-scoped. A tenant cannot list or disable another tenant's endpoint.

## Event payload

The first supported event is `payment.status_changed`.

```json
{
  "id": "event-uuid",
  "type": "payment.status_changed",
  "created_at": "2026-12-18T07:00:00+00:00",
  "data": {
    "payment_id": "payment-uuid",
    "amount_minor": 12500,
    "currency": "KES",
    "reference": "order-1001",
    "provider": "daraja",
    "provider_reference": "provider-reference",
    "previous_status": "processing",
    "status": "succeeded"
  }
}
```

Money is represented in integer minor units. Customer phone numbers and credentials are never included.

## Signature verification

FringePay sends these headers:

- `X-FringePay-Event-Id`: stable event ID for deduplication.
- `X-FringePay-Event`: event type.
- `X-FringePay-Signature`: timestamped HMAC-SHA256 signature.

The signature is computed over the exact request bytes:

```text
HMAC_SHA256(secret, timestamp + "." + raw_request_body)
```

The signature header format is `t=UNIX_SECONDS,v1=HEX_DIGEST`. Verify with a constant-time comparison, enforce a short timestamp tolerance, and deduplicate using the event ID. Verify the raw body before parsing JSON.

## Delivery semantics

Delivery is asynchronous and backed by a database outbox. A payment status transition and its notification records are committed in the same database transaction.

- Delivery is at-least-once, not exactly-once. Merchants must deduplicate by event ID.
- HTTP 2xx marks a delivery successful.
- Network errors, HTTP 408, 425, 429 and 5xx responses are retried with exponential backoff.
- Other non-2xx responses are dead-lettered.
- HTTP 410 disables the endpoint.
- Delivery attempts are bounded; exhausted events remain in the dead-letter state for operator investigation.
- Redirects are not followed.
- The worker uses an 8-second timeout and does not inherit proxy environment variables.

The signing secret is encrypted at rest with `FRINGEPAY_WEBHOOK_SECRET_ENCRYPTION_KEY`, a Fernet key. Generate one with:

```bash
python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
```

Configure the same key for API and worker processes. Back it up securely; losing it makes existing endpoint secrets undecryptable. Rotate it through a controlled migration/rotation procedure rather than replacing it blindly.


## Inspect and replay deliveries

All delivery-management routes require the tenant API key.

- `GET /v1/webhook-deliveries?limit=50&offset=0` lists the tenant's deliveries.
- Filter by endpoint with `endpoint_id`, or by state with `status` (`pending`, `processing`, `retry`, `delivered`, `dead_letter`, or `cancelled`).
- `GET /v1/webhook-deliveries/{delivery_id}` returns the event payload, endpoint URL, attempt count, latest HTTP status/error code, and timestamps.
- `POST /v1/webhook-deliveries/{delivery_id}/replay` requeues a dead-letter delivery only if its endpoint is still enabled.

Replay preserves the original event ID and payload so merchant receivers can deduplicate it as the same logical event. The attempt counter resets for the new delivery run and `replay_count` increments. Replay is not available for delivered, cancelled, pending, or processing deliveries. Delivery records and their original creation timestamps are retained.


## Per-attempt audit history

The delivery detail response includes an `attempt_history` array ordered by attempt number. Each record includes its outcome, HTTP response status when available, normalized error code, start time, and finish time. Records are append-only: retries and manual replays create new attempt records rather than overwriting earlier outcomes. This history is retained with the delivery and is tenant-scoped.
