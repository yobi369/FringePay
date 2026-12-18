# Merchant webhook secret rotation

Rotate an endpoint's signing secret with:

```http
POST /v1/webhook-endpoints/{endpoint_id}/rotate-secret
X-API-Key: <tenant API key>
```

The response contains the replacement `fpwhsec_` secret exactly once. Store it in your secret manager immediately; FringePay does not provide a read-back endpoint.

## Safe cutover

- The new secret is used for delivery attempts claimed after the rotation transaction commits.
- A delivery already claimed before rotation may still finish with the previous secret.
- Keep accepting signatures from the previous secret for **24 hours** after the response's `previous_secret_valid_until` timestamp.
- Configure the receiver to accept either the old or new secret during that overlap, then remove the old secret after the deadline.
- Retries and manual replays claimed after rotation use the new secret. Event IDs and payloads remain unchanged.
- Rotation does not disable the endpoint, cancel queued deliveries, or expose the previous secret.
- The endpoint must be enabled and owned by the authenticated tenant. Unknown or cross-tenant IDs return 404; disabled endpoints return 409.

Each rotation writes an append-only metadata record containing the tenant, endpoint, rotation time, and overlap deadline. It never stores the plaintext secret in the audit record.

Treat the rotation response as sensitive. Do not log it, paste it into tickets, or commit it to source control.
