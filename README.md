# PaySplit

PaySplit automatically routes confirmed salary payments into user-configured
Wallets and Beneficiaries. This repository contains the backend API.

## Local development

Requirements: Python 3.12+ and Docker Compose.

1. Copy `.env.example` to `.env` for local development.
2. Start PostgreSQL and the local email inbox with `docker compose up -d db mailpit`.
3. Install the project and development dependencies:

   ```sh
   python -m venv .venv
   . .venv/bin/activate
   python -m pip install -e ".[dev]"
   ```

4. Apply database migrations:

   ```sh
   alembic upgrade head
   ```

5. Start the API:

   ```sh
   uvicorn paysplit_api.main:app --reload
   ```

The API is available at `http://localhost:8000`; interactive OpenAPI docs are at
`http://localhost:8000/docs`; ReDoc is at `/redoc` and the OpenAPI schema is at
`/openapi.json`. See the [API guide](docs/api.md) for endpoint groups, examples,
authentication, and error handling. `GET /health` checks that the process is
running, and `GET /health/ready` also checks the PostgreSQL connection. All API
routes are prefixed with `/api/v1`; health and documentation URLs remain at the
root.
Emails sent in local development can be viewed at `http://localhost:8025`.

## Supabase PostgreSQL

The API and Alembic migrations can use a Supabase PostgreSQL project through
`DATABASE_URL`. See the [Supabase PostgreSQL setup guide](docs/supabase-postgres.md)
for connection-string requirements, schema-only migration steps, and verification.

Run tests with `pytest` and lint with `ruff check .`.

## GitHub Actions and Render

GitHub Actions runs lint and tests for pull requests and pushes to `main`.
Successful pushes to `main` apply pending Alembic migrations to Supabase, then
trigger a Render deploy. You can also manually run the workflow on `main` from
the GitHub **Actions** tab. Add the Supabase connection URL as the repository
secret `SUPABASE_DATABASE_URL` and the service's deploy hook URL as
`RENDER_DEPLOY_HOOK_URL` in GitHub **Settings → Secrets and variables →
Actions**. If Render automatic deploys are enabled, disable them to avoid
duplicate deploys.

## Authentication

The API provides registration, email verification and resend, sign-in, sign-out,
current-user lookup, and password-reset request/confirmation under
`/api/v1/auth`. Email verification supports both a clickable verification link
and copying the token into the verification request.
Passwords must be 12-128 characters. Verification links expire after 24 hours;
password-reset links expire after 1 hour; sessions expire after 7 days. One-time
tokens are stored as hashes, and password reset revokes active sessions.
Password-reset requests use a generic response whether or not an account exists.

Registration is limited to 5 requests per client IP per hour, sign-in to 10 per
15 minutes, and verification/password-reset emails to 3/5 requests per IP per hour. SMTP settings
are configurable through environment variables. Local development uses Mailpit;
production must configure an approved SMTP sandbox or provider and use TLS, plus
a unique `RATE_LIMIT_SECRET` of at least 32 characters. On Render, verification
links use the public URL supplied automatically by the hosting platform; local
development defaults to `http://localhost:8000`.

For Postmark, enable SMTP for the server and configure `SMTP_HOST=smtp.postmarkapp.com`,
`SMTP_PORT=587`, `SMTP_STARTTLS=true`, and `SMTP_USE_SSL=false`. Set both
`SMTP_USERNAME` and `SMTP_PASSWORD` to the Postmark Server API Token, and use a
verified sender address in `EMAIL_FROM_ADDRESS`. The mailer uses Postmark's
default transactional message stream. Keep the token in your deployment's
secret environment variables; never commit it.

## Profile and identity verification

Verified users can read or update their profile under `/api/v1/profile`. Nigerian phone
numbers are validated and stored in E.164 format. Identity verification starts
with `POST /api/v1/kyc/verifications` using `{"document_type":"bvn"}` or
`{"document_type":"nin"}`; users complete the hosted Dojah EasyOnboard flow, and
can check its status under `/api/v1/kyc/verifications/{id}` or refresh it with
`POST /api/v1/kyc/verifications/{id}/refresh`. The Dojah webhook endpoint is
`/api/v1/kyc/webhooks/dojah`.

Configure `DOJAH_BASE_URL`, `DOJAH_APP_ID`, `DOJAH_SECRET_KEY`,
`DOJAH_WEBHOOK_SECRET`, and `DOJAH_WIDGET_ID` from the Dojah sandbox account.
The sandbox URL is the default. Do not send BVN/NIN values to this API or store
identity documents or raw provider responses; only verification status and
provider references are retained. The API approves a verification only when
Dojah reports successful identity and liveness checks.

## Financial eligibility

`GET /api/v1/financial-eligibility` reports whether a verified user can perform
financial actions and, if not, the current KYC requirement. Eligibility requires
an approved KYC record; KYC is approved only after Dojah confirms identity and
liveness. Profile and verification setup remain available while verification is
pending. Every future money-moving route must use the shared
`require_financial_eligibility` dependency so direct API calls receive the same
gate as client applications.

## Salary accounts and pay-ins

Eligible Nigerian users with a saved phone number can request a Paystack
dedicated virtual account at `POST /api/v1/salary-account`; the account is returned by
`GET /api/v1/salary-account`. Confirmed incoming NGN payments are recorded from signed
Paystack `charge.success` webhooks at `POST /api/v1/webhooks/paystack` and can be
reviewed at `GET /api/v1/salary-account/payins`. Amounts are stored as integer kobo,
and provider references are unique so webhook retries do not duplicate
receipts. Configure a Paystack test key with `PAYSTACK_SECRET_KEY`; do not use
live credentials for local testing. See Paystack's [Customer API](https://paystack.com/docs/api/customer/)
and [Dedicated Virtual Account API](https://paystack.com/docs/api/dedicated-virtual-account/)
for provider prerequisites and sandbox account availability.

## Wallets and Beneficiaries

Authenticated users can manage Wallets at `/api/v1/wallets` and bank Beneficiaries at
`/api/v1/beneficiaries`, with user-defined categories. Wallets optionally accept an
NGN target amount in minor units; balances are derived from ledger entries.
Nigerian beneficiary account numbers and bank codes are
validated. Account numbers are retained for future payouts but API responses
expose only their last four digits. Deleting a Wallet or Beneficiary archives it
rather than removing the row, preserving references for future transaction
history.

`GET /api/v1/wallets/{wallet_id}/balance` returns the Wallet's NGN balance in minor
units, derived from its ledger entries. A Wallet with no ledger account has a
zero balance; archived Wallets and Wallets owned by another user are not
accessible through this endpoint.

## Split rules

Users can create one split rule per active Wallet or Beneficiary at
`/api/v1/split-rules`. Rules support fixed NGN minor-unit amounts or percentages of the
original confirmed salary payment, priorities from 1 to 10, draft creation,
explicit activation, pausing, resuming, editing, and soft deletion. The API
orders rules by priority and creation time. Confirmed pay-ins automatically
evaluate active rules; internal Wallet allocations are posted to the ledger.
Eligible Beneficiary rules reserve funds in the ledger and enqueue a durable
Paystack transfer. Ineligible rules remain skipped.

## Split allocation preview

`GET /api/v1/salary-account/payins/{payin_id}/split-preview` returns a read-only
projection of active rules for one confirmed salary pay-in. Percentage rules
use the original pay-in amount and round down to whole minor units; rules run
in priority order, and a rule that cannot be fully funded is skipped while
later rules are still evaluated. Available funds include previously unallocated
salary-account balance, and the preview applies financial-eligibility
restrictions. Previewing is read-only. Once a pay-in has been executed, its
recorded result is available from
`/api/v1/salary-account/payins/{payin_id}/split-execution`.
Eligible users can also run active rules against their current available salary
balance with `POST /api/v1/salary-account/split-executions/run-now`. Supply an
`Idempotency-Key` header; retrying with the same key returns the original
execution, while a new key starts a deliberate new run. Beneficiary transfers
continue through the transfer outbox. Retrieve an execution, including a manual
run's transfer status, from `GET /api/v1/split-executions/{execution_id}`.

## Transaction and split history

`GET /api/v1/transactions` returns a paginated, newest-first ledger history for the
authenticated user. Use `limit`, `offset`, `start_date`, and `end_date` to
page or filter by posting date; `GET /api/v1/transactions/{transaction_id}` returns
the owner's transaction details and their ledger entries. System ledger
accounts and other users' entries are not exposed.

`GET /api/v1/split-executions` returns paginated execution summaries and supports
`status`, `trigger_type`, `start_date`, and `end_date` filters. Retrieve the
full allocation and transfer details with
`GET /api/v1/split-executions/{execution_id}`.

Download an owner-scoped PDF receipt with
`GET /api/v1/transactions/{transaction_id}/receipt.pdf`. CSV and PDF statements are
available from `GET /api/v1/statements.csv` and `GET /api/v1/statements.pdf`; both require
inclusive `start_date` and `end_date` query parameters and include debit,
credit, and internal-movement totals. Exports are limited to 10,000
transactions per request and use private, non-cacheable responses.

## Audit and notifications

The API records audit events for successful sign-ins, verification changes,
salary receipts, split-rule changes, split executions, and beneficiary-transfer
status changes. Audit details omit passwords, identity numbers, bank-account
numbers, and raw provider responses. Users can read their in-app notices at
`GET /api/v1/notifications`, filter unread notices with `unread_only=true`, and mark
one read with `POST /api/v1/notifications/{notification_id}/read`.

`GET /api/v1/notification-preferences` and `PUT /api/v1/notification-preferences` manage the
optional split-execution email and in-app notices. Security, verification, and
financial service notices remain enabled regardless of these optional
preferences. Events are deduplicated by user and event key; pending email is
delivered by a retrying outbox worker. Run
`python -m paysplit_api.notifications.worker` as a separate process alongside
the API and transfer worker. Scheduled-split and monthly-summary notices are
not enabled because those features are outside the current product scope.

## Administrator API

Administrators can inspect users at `GET /api/v1/admin/users` and
`GET /api/v1/admin/users/{user_id}`, and review paginated ledger transactions at
`GET /api/v1/admin/transactions` (optionally filtered by `user_id`, `start_date`, and
`end_date`). These endpoints omit passwords, phone numbers, bank details, and
raw provider data. Administrator access uses the `is_admin` database role;
new accounts are non-admin by default. Grant or revoke the role only through a
controlled database administration process (for example, updating the verified
account's `is_admin` flag through a restricted database console), and record the
change in the operator's access-control process. Admin user and transaction
reads and sandbox pay-ins are recorded in the audit log.

In development and test environments only, an administrator can create a
synthetic confirmed pay-in for an eligible user with an active salary account
using `POST /api/v1/admin/users/{user_id}/sandbox-payins` and an `Idempotency-Key`
header. The API posts the synthetic receipt to a separate sandbox clearing
account and runs the normal split execution flow. Repeating a key with the
same amount returns the original result; using it with a different amount is
rejected. This endpoint is disabled outside development and test environments
and does not call Paystack.

## Ledger

Each confirmed salary pay-in is recorded as a balanced double-entry ledger
transaction: a debit to the Paystack clearing asset account and a credit to the
user's salary liability account. The receipt and ledger entries commit
atomically, and existing receipts are backfilled by the migration. Ledger
postings also record internal Wallet allocations and reserve funds for
Beneficiary transfers. Run `python -m paysplit_api.transfers.worker` as a
separate process alongside the API to dispatch and reconcile transfers. The
worker uses `PAYSTACK_SECRET_KEY`, retries uncertain outcomes with stable
references, and polls pending transfers; signed transfer webhooks are also
reconciled at `POST /api/v1/webhooks/paystack`. `GET /api/v1/salary-account/balance` reports
the user's available salary liability after Wallet allocations and pending
Beneficiary reservations; accounts without a ledger account report zero.
Beneficiary balance endpoints are not implemented. Transfers requiring provider
OTP authorization are released as failed; OTP completion and transfer-fee
accounting are not implemented yet.

## Architecture

The API uses FastAPI, SQLAlchemy, Alembic, and PostgreSQL. Runtime settings are
loaded from environment variables; never commit `.env` or provider credentials.
Database models and their migrations will be added alongside the feature branches
that introduce them.
