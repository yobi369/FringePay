# Payment listing API

## List payments

`GET /v1/payments` returns payments belonging only to the tenant identified by the supplied API key.

### Authentication

Send the tenant API credential in the `X-API-Key` header.

### Query parameters

| Parameter | Default | Bounds | Description |
|---|---:|---:|---|
| `limit` | 50 | 1–100 | Maximum number of records returned |
| `offset` | 0 | 0–100000 | Number of matching records to skip |
| `status` | — | Payment lifecycle enum | Optional exact status filter: pending, processing, succeeded, failed, or cancelled |

Results are ordered newest-first, with payment ID as a stable tie-breaker. The `total` field is the number of records matching the tenant and optional status filter before pagination.

### Example

```http
GET /v1/payments?limit=25&offset=0&status=succeeded
X-API-Key: fp_test_your_tenant_key
```

### Response

```json
{
  "items": [
    {
      "id": "payment-uuid",
      "amount_minor": 1250,
      "currency": "KES",
      "reference": "order-001",
      "provider": "sandbox",
      "provider_reference": null,
      "status": "succeeded"
    }
  ],
  "limit": 25,
  "offset": 0,
  "total": 1
}
```

An empty result is returned as an empty `items` array and a zero `total`. Invalid query parameters return HTTP 422. Missing or invalid API credentials return HTTP 401.

The endpoint is read-only. It does not trigger provider calls, mutate payment state, or expose phone numbers or provider credentials.
