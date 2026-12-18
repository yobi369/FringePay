# Operator token lifecycle

FringePay operator credentials are supplied through deployment configuration, not created or stored by an HTTP endpoint. The preferred setting is `FRINGEPAY_OPERATOR_API_TOKENS`, a JSON object mapping stable operator IDs to unique random tokens. Authentication changes take effect after the API process reloads its configuration (normally by restarting/redeploying the service).

## Generate a token

Generate at least 32 random bytes with a cryptographically secure generator. For example:

```sh
openssl rand -hex 32
```

Treat the output as a password. Deliver it to the assigned operator through an approved secret-sharing channel. Do not put real values in source control, tickets, chat, shell history, or application logs.

## Rotate one operator without interrupting others

1. Generate a new token for the same operator ID.
2. Update `FRINGEPAY_OPERATOR_API_TOKENS` in the deployment secret manager. Replace only that operator's value; leave other operators' entries unchanged.
3. Restart or redeploy the API so the new configuration is loaded.
4. Verify an authenticated operator request succeeds with the new token and that its audit event records the expected operator ID.
5. Verify the old token is rejected with HTTP 401.
6. Confirm the new token is stored securely and never logged or committed.

Because configuration is replaced as a unit, coordinate the deployment and handoff. Avoid leaving the old token in any secondary environment or secret version that may later be redeployed.

## Revoke an operator immediately

1. Remove the operator's entry from `FRINGEPAY_OPERATOR_API_TOKENS`.
2. If the legacy `FRINGEPAY_OPERATOR_API_TOKEN` is configured and shared with that operator, rotate or remove it as well; it cannot selectively revoke one person.
3. Restart or redeploy every API instance that accepts operator requests.
4. Confirm the removed token receives HTTP 401 and unaffected named operators still authenticate.
5. Record the incident/change reference and the operator ID in the organization's change-management system. Never record the token itself.

A removed credential is rejected only by processes that have loaded the updated configuration. Ensure all replicas have restarted before treating revocation as complete.

## Legacy shared-token migration

The single `FRINGEPAY_OPERATOR_API_TOKEN` setting remains for migration compatibility and is attributed to `operator-token`, not an individual. To migrate:

1. Issue unique tokens to each operator and configure them in `FRINGEPAY_OPERATOR_API_TOKENS`.
2. Deploy and verify each named identity independently.
3. Remove `FRINGEPAY_OPERATOR_API_TOKEN` from every environment.
4. Redeploy and verify the legacy token no longer authenticates.

## Operational safeguards

- Use a different random token per operator and per environment.
- Keep tokens in a managed secret store; restrict read/write access and enable secret-version auditing.
- Rotate credentials when an operator leaves, a device is lost, or exposure is suspected.
- Do not include credentials in URLs, query strings, audit metadata, error messages, or logs.
- Test both positive and negative authentication after every change.
- Keep at least one authorized break-glass operator identity under controlled custody; do not share a normal operator token.
- Operator token changes are deployment-configuration changes. The current API does not expose endpoints to create, list, rotate, or revoke operator tokens at runtime.
