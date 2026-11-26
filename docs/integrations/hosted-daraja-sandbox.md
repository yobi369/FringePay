# Hosted Daraja sandbox verification

This workflow runs on a temporary GitHub-hosted runner. It is intended for developers who cannot run Docker or install local tooling. It does not deploy FringePay and it cannot process live payments.

## Configure repository secrets

In the GitHub repository, open **Settings → Secrets and variables → Actions → New repository secret** and add:

- `FRINGEPAY_DARAJA_CONSUMER_KEY`
- `FRINGEPAY_DARAJA_CONSUMER_SECRET`
- `FRINGEPAY_DARAJA_SHORTCODE`
- `FRINGEPAY_DARAJA_PASSKEY`
- `FRINGEPAY_DARAJA_TEST_PHONE`

Use credentials from a Daraja sandbox application and a sandbox-supported test MSISDN in international Kenyan format (`2547XXXXXXXX` or `2541XXXXXXXX`). Do not use production credentials or a real-money payment number. Never paste these values into a chat, issue, commit, or workflow log.

The workflow generates a temporary Fernet key and callback token for its disposable database. Those values are not saved as repository secrets.

## Run the check

1. Open the repository's **Actions** tab.
2. Select **Daraja sandbox end-to-end check**.
3. Choose **Run workflow** on the `main` branch.
4. Tick the confirmation that one KSh 1 sandbox STK Push will be sent.
5. Run the workflow and approve the prompt on the configured sandbox test number if the Daraja sandbox requires it.

The workflow creates an isolated tenant, reserves one KSh 1 payment, starts the separate worker, and waits up to 15 minutes for Daraja's authenticated status-query path to confirm success. It also checks worker liveness and the outbox queue at the end. It uses a temporary PostgreSQL service and destroys the runner when the job ends.

## Scope and limitations

- This validates real Daraja sandbox STK Push initiation and status-query reconciliation. It does **not** verify public callback delivery; callback authentication and replay handling remain covered by automated tests.
- The callback URL in this workflow is a syntactically valid placeholder because this run does not expose a public callback tunnel.
- A sandbox success is not evidence of a live payment, settlement, or movement of funds.
- The workflow deliberately hardcodes Daraja's sandbox environment. The application rejects Daraja live endpoints.
- If the workflow fails, check the GitHub Actions step output for the failure category. Do not publish repository secrets or copy raw environment dumps into an issue.
