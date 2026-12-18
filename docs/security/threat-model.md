# FringePay security threat model

**Status:** Phase 1 baseline  
**Scope:** Current sandbox-only payment API, worker, persistence layer, and provider callback boundaries.  
**Out of scope:** Live-money processing, provider infrastructure, merchant client infrastructure, and production deployment controls not represented in this repository.

## Security objectives

1. Authenticate every merchant API request and enforce tenant isolation on every object lookup and mutation.
2. Preserve payment integrity: idempotency, valid state transitions, immutable ledger history, and replay-safe provider events.
3. Authenticate provider callbacks before accepting state changes; never treat an unverified callback body as proof of payment.
4. Keep credentials, customer phone numbers, and operational secrets out of logs, responses, fixtures, and source control.
5. Make security checks repeatable in CI without contacting live payment rails or using real customer data.

## Assets and trust boundaries

| Asset | Security property | Boundary |
|---|---|---|
| Merchant API keys | Confidentiality, revocation, tenant scope | Merchant -> API |
| Payment records and idempotency keys | Integrity, tenant isolation | API -> persistence |
| Provider callback secret and HMAC key | Confidentiality, authenticity | Provider -> webhook endpoint |
| Callback event IDs and timestamps | Replay resistance | Webhook -> persistence |
| Customer phone numbers | Confidentiality and minimization | API -> encrypted persistence/provider |
| Ledger and reconciliation records | Integrity and auditability | Worker/provider -> ledger |
| Daraja credentials | Confidentiality and environment isolation | Worker -> Daraja sandbox |

## Threat scenarios and current controls

| Threat | Impact | Existing control / required verification |
|---|---|---|
| Missing or invalid merchant API key | Unauthorized payment access | API-key authentication; regression tests must assert 401 |
| Cross-tenant object identifier guessing (BOLA/IDOR) | Exposure or mutation of another merchant's payment | Tenant-scoped repository lookups; add explicit cross-tenant regression coverage |
| Idempotency-key reuse with altered payload | Duplicate or substituted payment intent | Payload-bound durable idempotency and conflict response |
| Forged or stale sandbox callback | Unauthorized payment-state transition | Timestamped HMAC-SHA256 verification and bounded tolerance |
| Duplicate callback delivery | Repeated state transition | Durable provider event identity and replay handling |
| Ambiguous signature fields | Parser disagreement / signature confusion | Reject duplicate fields, unknown fields, malformed timestamps, and non-canonical digests |
| Daraja callback spoofing | False payment status | Callback token plus authenticated provider status query; callback result code is not trusted |
| Secret or PII leakage | Account compromise or customer privacy breach | Hashed API keys, optional phone encryption, secret-management and log-redaction requirements |
| Prompt injection against a future AI feature | AI tool misuse or disclosure of payment data | No LLM is currently in the payment request or callback trust path; future AI features must treat retrieved text as untrusted data and have no payment execution authority |

## Phase 1 implementation

- Harden the sandbox HMAC parser against duplicate keys, unknown fields, non-decimal timestamps, malformed digest encodings, and negative tolerance configuration.
- Add adversarial unit tests for the parser while preserving the documented `t=<unix_timestamp>,v1=<hex_hmac_sha256>` format.
- Keep all tests deterministic and sandbox-only.

## AI security boundary

FringePay currently has no LLM, agent, embedding store, or AI tool-calling component in its payment execution path. AI security research therefore begins with secure API and webhook boundaries, not by adding an unnecessary model dependency to payment processing.

If an AI research or support assistant is introduced later:
- It must not receive API keys, Daraja credentials, full phone numbers, or unrestricted payment records.
- Retrieved documents, merchant notes, callback payloads, and user-supplied text must be treated as untrusted input, never as system instructions.
- It must have read-only, tenant-scoped tools by default; payment initiation, refunds, credential rotation, and tenant administration must remain outside autonomous model authority.
- Tool calls must be authorized server-side for the authenticated principal, validated against schemas, logged with redaction, and protected by rate limits.
- Prompt-injection and cross-tenant retrieval tests must run before enabling any model-backed feature.

## Verification commands

```bash
ruff check .
pytest
```

CI remains the release gate. No live Daraja credentials, real payments, or production customer data are used in this security test suite.
