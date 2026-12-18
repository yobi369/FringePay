# Merchant API key rotation

## Endpoint

`POST /v1/api-keys/rotate`

Authenticate with the current tenant credential in `X-API-Key`.

Request:

```json
{
  "label": "scheduled-rotation"
}
```

A successful response contains the replacement `fp_test_` credential exactly once:

```json
{
  "rotated": true,
  "api_key": "fp_test_<one-time-secret>",
  "key_prefix": "fp_test_<prefix>",
  "message": "Store this key securely; it will not be shown again."
}
```

## Rotation behavior

- The replacement credential is generated with high entropy and only its SHA-256 hash is persisted.
- The presented credential is revoked in the same database transaction that stores the replacement.
- A failed transaction leaves the original credential active; a successful response means the old key can no longer authenticate.
- The endpoint is tenant-scoped using the tenant resolved from the presented key.
- Suspended tenants cannot rotate credentials.
- The plaintext replacement is returned only in the successful rotation response. Store it in a secrets manager immediately.
- Rotate one integration at a time and update its secret before restarting dependent workloads. This endpoint performs immediate revocation; it does not provide an overlap window.

If the response is lost after the transaction commits, the replacement cannot be recovered. Use the tenant's trusted administrative recovery process to issue another credential.
