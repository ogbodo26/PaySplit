# PaySplit API guide

This guide covers the currently implemented HTTP API. The running FastAPI
application is the contract source: browse `/docs` or `/redoc`, or download the
OpenAPI schema from `/openapi.json`. These endpoints are served by the API
process; replace `http://localhost:8000` in the examples with the deployment's
base URL.

All API routes are prefixed with `/api/v1`. The health endpoints remain at
`/health` and `/health/ready`; documentation remains at `/docs`, `/redoc`, and
`/openapi.json`.

## Conventions

- Unless noted otherwise, request and response bodies use JSON and endpoints
  require a bearer access token.
- Resource IDs are UUIDs. Timestamps are ISO 8601; stored API times are UTC.
- All monetary values are integer NGN kobo (`amount_minor`, `balance_minor`).
  Do not convert money through binary floating-point.
- Date filters use `YYYY-MM-DD`. When both are provided, `start_date` must not
  be later than `end_date`; history and statement date ranges are inclusive.
- A `204 No Content` response has no response body.
- Paginated endpoints return `items`, `total`, `limit`, and `offset` unless
  their response shape is otherwise noted. See OpenAPI for each endpoint's
  exact limits and defaults.

## Authentication

Register, then verify the email using the clickable link or by submitting the
token from the email to the verification endpoint. Then sign in.
Login returns a bearer token that expires after seven days:

```sh
curl -sS -X POST http://localhost:8000/api/v1/auth/login \
  -H 'Content-Type: application/json' \
  -d '{"email":"ari@example.com","password":"a-strong-password"}'
```

Example response:

```json
{
  "access_token": "<access-token>",
  "token_type": "bearer",
  "expires_at": "2026-12-20T12:00:00Z",
  "user": {
    "id": "8fd27f2c-9904-4f4a-9c75-b0cd8858bfc2",
    "first_name": "Ari",
    "last_name": "User",
    "email": "ari@example.com",
    "email_verified": true
  }
}
```

Send the token on protected routes:

```sh
curl http://localhost:8000/api/v1/auth/me \
  -H 'Authorization: Bearer <access-token>'
```

Passwords must be 12-128 characters at registration and reset. Email
verification tokens expire after 24 hours; password-reset tokens expire after
one hour. Reset requests return the same message whether or not an account
exists. Signing out revokes the current session; password reset revokes all
active sessions for that user.

| Method | Path | Purpose |
|---|---|---|
| `POST` | `/api/v1/auth/register` | Register; sends a verification email (`201`). |
| `GET` | `/api/v1/auth/verify-email?token=...` | Verify using the clickable email link. |
| `POST` | `/api/v1/auth/verify-email` | Verify by submitting the copied token in JSON. |
| `POST` | `/api/v1/auth/resend-verification` | Request another verification email. |
| `POST` | `/api/v1/auth/login` | Sign in and receive a bearer token. |
| `POST` | `/api/v1/auth/logout` | Revoke the current session (`204`). |
| `GET` | `/api/v1/auth/me` | Read the authenticated user's basic account details. |
| `POST` | `/api/v1/auth/password-reset/request` | Request a reset email. |
| `POST` | `/api/v1/auth/password-reset/confirm` | Consume a reset token and set a password. |

Authentication rate limits are applied by client IP: registration 5/hour,
login 10/15 minutes, verification resend 3/hour, and password-reset request
5/hour. A rate-limited response is `429`.

## Profile, verification, and financial eligibility

| Method | Path | Purpose |
|---|---|---|
| `GET` | `/api/v1/profile` | Read profile details. |
| `PATCH` | `/api/v1/profile` | Update one or more profile fields. |
| `POST` | `/api/v1/kyc/verifications` | Start hosted verification using `{"document_type":"bvn"}` or `{"document_type":"nin"}` (`201`). |
| `GET` | `/api/v1/kyc/verifications/{verification_id}` | Read verification status. |
| `POST` | `/api/v1/kyc/verifications/{verification_id}/refresh` | Refresh status from the KYC provider. |
| `POST` | `/api/v1/kyc/webhooks/dojah` | Receive a signed Dojah callback (`204`). |
| `GET` | `/api/v1/financial-eligibility` | Read whether financial actions are currently allowed. |

Financial actions require an approved KYC record. Profile completion and
verification can happen before approval. Do not send BVN/NIN values to this API
or log raw identity data. Verification is completed through the hosted Dojah
flow; the webhook requires the `x-dojah-signature` header.

## Wallets and beneficiaries

| Method | Path | Purpose |
|---|---|---|
| `POST` | `/api/v1/wallets` | Create a Wallet (`201`). |
| `GET` | `/api/v1/wallets` | List the caller's active Wallets. |
| `GET` | `/api/v1/wallets/{wallet_id}` | Read a Wallet. |
| `PATCH` | `/api/v1/wallets/{wallet_id}` | Update Wallet name, category, or target. |
| `DELETE` | `/api/v1/wallets/{wallet_id}` | Archive a Wallet (`204`). |
| `GET` | `/api/v1/wallets/{wallet_id}/balance` | Read derived Wallet balance. |
| `POST` | `/api/v1/beneficiaries` | Create a bank Beneficiary (`201`). |
| `GET` | `/api/v1/beneficiaries` | List the caller's active Beneficiaries. |
| `GET` | `/api/v1/beneficiaries/{beneficiary_id}` | Read a Beneficiary. |
| `PATCH` | `/api/v1/beneficiaries/{beneficiary_id}` | Update Beneficiary details. |
| `DELETE` | `/api/v1/beneficiaries/{beneficiary_id}` | Archive a Beneficiary (`204`). |

Wallet and Beneficiary routes are owner-scoped. Wallet target amounts and
balances are in minor units. A Beneficiary request uses a three-digit bank code
and a ten-digit account number; responses expose only a masked account number.
Archiving preserves history and does not physically delete the record.

Example Wallet:

```json
{
  "name": "Emergency savings",
  "category": "Savings",
  "target_amount_minor": 5000000
}
```

Example Beneficiary:

```json
{
  "name": "Rent",
  "category": "Housing",
  "bank_name": "Example Bank",
  "bank_code": "058",
  "account_number": "1234567890"
}
```

## Salary accounts and pay-ins

| Method | Path | Purpose |
|---|---|---|
| `POST` | `/api/v1/salary-account` | Provision an eligible user's dedicated salary account (`201` when created, `200` when already present). |
| `GET` | `/api/v1/salary-account` | Read the caller's salary account. |
| `GET` | `/api/v1/salary-account/balance` | Read available salary balance in minor units. |
| `GET` | `/api/v1/salary-account/payins?limit=50` | List confirmed pay-ins (limit 1-100). |
| `POST` | `/api/v1/webhooks/paystack` | Receive signed Paystack pay-in or transfer events (`204`). |

Salary accounts are available to eligible Nigerian users with a saved phone
number. Confirmed Paystack `charge.success` events create pay-in receipts,
balanced ledger postings, and automatic split executions in one database
transaction. Provider references are deduplicated. Configure provider
credentials on the server; do not send them from clients. Paystack webhook
requests require `x-paystack-signature` and are limited to 1 MiB.

## Split rules and execution

Create a draft rule and activate it explicitly. Destinations may have at most
one active split rule. Fixed amounts are positive kobo amounts; percentages are
greater than zero through 100 inclusive with at most two decimal places.
Priorities are 1-10; lower priority numbers are evaluated first. Percentage
amounts are calculated from the original pay-in and rounded down to kobo.

Example fixed-amount rule:

```json
{
  "name": "Emergency savings",
  "destination_type": "wallet",
  "destination_id": "8fd27f2c-9904-4f4a-9c75-b0cd8858bfc2",
  "allocation": {"method": "fixed_amount", "amount_minor": 250000},
  "priority": 1
}
```

| Method | Path | Purpose |
|---|---|---|
| `POST` | `/api/v1/split-rules` | Create a draft rule (`201`). |
| `GET` | `/api/v1/split-rules` | List rules; optional `status` filter. |
| `GET` | `/api/v1/split-rules/{rule_id}` | Read a rule. |
| `PATCH` | `/api/v1/split-rules/{rule_id}` | Update rule fields. Destination type and ID must be supplied together. |
| `POST` | `/api/v1/split-rules/{rule_id}/activate` | Activate a draft rule. |
| `POST` | `/api/v1/split-rules/{rule_id}/pause` | Pause a rule. |
| `POST` | `/api/v1/split-rules/{rule_id}/resume` | Resume a paused rule. |
| `DELETE` | `/api/v1/split-rules/{rule_id}` | Soft-delete a rule (`204`). |
| `GET` | `/api/v1/salary-account/payins/{payin_id}/split-preview` | Preview a pay-in's split without posting ledger entries. |
| `POST` | `/api/v1/salary-account/split-executions/run-now` | Run active rules against available salary balance. |
| `GET` | `/api/v1/salary-account/payins/{payin_id}/split-execution` | Read the execution for a pay-in. |
| `GET` | `/api/v1/split-executions/{execution_id}` | Read execution and allocation details. |
| `GET` | `/api/v1/split-executions` | List paginated executions. |

`run-now` requires an `Idempotency-Key` header (1-128 non-whitespace
characters), financial eligibility, an existing salary account, available
balance, and active rules. Retrying the same key returns the original
execution; use a new key for a deliberate new run. Beneficiary payments are
asynchronous and can remain `pending` until provider reconciliation.

The execution list supports `status`, `trigger_type` (`automatic` or `manual`),
`start_date`, and `end_date`. Split preview is read-only and returns `409` if
the pay-in already has an execution; retrieve the saved result instead.

## Transactions and statements

| Method | Path | Purpose |
|---|---|---|
| `GET` | `/api/v1/transactions` | List paginated transaction history. |
| `GET` | `/api/v1/transactions/{transaction_id}` | Read an owned transaction and its user ledger entries. |
| `GET` | `/api/v1/transactions/{transaction_id}/receipt.pdf` | Download an owner-scoped PDF receipt. |
| `GET` | `/api/v1/statements.csv?start_date=YYYY-MM-DD&end_date=YYYY-MM-DD` | Download an inclusive-date CSV statement. |
| `GET` | `/api/v1/statements.pdf?start_date=YYYY-MM-DD&end_date=YYYY-MM-DD` | Download an inclusive-date PDF statement. |

Transaction history supports `limit` (1-100), `offset` (0-10,000),
`start_date`, and `end_date`. Statement exports require both dates, are limited
to 10,000 transactions, and include debit, credit, and internal-movement
totals. Responses are private and non-cacheable. System ledger accounts and
other users' entries are not returned.

## Notifications

| Method | Path | Purpose |
|---|---|---|
| `GET` | `/api/v1/notifications` | List in-app notifications; supports `unread_only`, `limit` (1-100), and `offset`. |
| `POST` | `/api/v1/notifications/{notification_id}/read` | Mark an owned in-app notification read. |
| `GET` | `/api/v1/notification-preferences` | Read optional email and in-app preferences. |
| `PUT` | `/api/v1/notification-preferences` | Set both optional preference flags. |

Security, verification, and financial service notifications are mandatory and
cannot be disabled with optional preferences. Duplicate events are deduplicated.
Email delivery is asynchronous; run the notification worker in the deployment.

## Administrator endpoints

Admin routes require an authenticated user whose database `is_admin` flag is
true. There is no public API for granting this role.

| Method | Path | Purpose |
|---|---|---|
| `GET` | `/api/v1/admin/users` | List users; optional exact `email`, `limit` (1-100), and `offset`. |
| `GET` | `/api/v1/admin/users/{user_id}` | Inspect one user. |
| `GET` | `/api/v1/admin/transactions` | Inspect ledger transactions; optional `user_id`, `start_date`, `end_date`, `limit` (1-100), and `offset`. |
| `POST` | `/api/v1/admin/users/{user_id}/sandbox-payins` | Create an idempotent synthetic pay-in in development/test only. |

Admin inspection omits password hashes, phone numbers, bank details, and raw
provider data; reads and sandbox pay-ins are audited. Sandbox pay-ins require
an eligible user with an active salary account and an `Idempotency-Key` header
(8-128 characters). Example body:

```json
{"amount_minor": 100000}
```

The sandbox endpoint does not call Paystack. It posts to a separate sandbox
clearing account and runs normal split execution. Reusing the same key and
amount returns the original result (`200`); changing the amount for that key
returns `409`. The route is disabled outside `development` and `test`.

## Health checks

| Method | Path | Purpose |
|---|---|---|
| `GET` | `/health` | Process liveness. |
| `GET` | `/health/ready` | Readiness, including database connectivity. |

## Errors and client handling

Errors use the FastAPI JSON shape `{"detail": ...}`. `detail` may be a string,
an object for a domain error, or a list of validation issues. Clients should
handle at least:

| Status | Meaning |
|---|---|
| `400` | Invalid or expired one-time token or provider payload. |
| `401` | Missing/invalid bearer credentials or invalid webhook signature. |
| `403` | Email/KYC requirement, ineligible financial action, or non-admin user. |
| `404` | Resource not found or not owned by the caller. |
| `409` | Duplicate/conflicting state, idempotency mismatch, or already-executed preview. |
| `413` | Oversized request or statement export. |
| `422` | Request validation failure, such as a malformed UUID or invalid field. |
| `429` | Rate limit exceeded. |
| `502` / `503` | Provider returned an invalid response or is unavailable. |

Do not log bearer tokens, passwords, reset/verification tokens, identity
numbers, account numbers, provider credentials, or raw webhook bodies.
Validation details can contain rejected input; avoid logging complete error
responses without redaction.
