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
`http://localhost:8000/docs`. `GET /health` checks that the process is running,
and `GET /health/ready` also checks the PostgreSQL connection.
Emails sent in local development can be viewed at `http://localhost:8025`.

Run tests with `pytest` and lint with `ruff check .`.

## Authentication

The API provides registration, email verification and resend, sign-in, sign-out,
current-user lookup, and password-reset request/confirmation under `/auth`.
Passwords must be 12-128 characters. Verification links expire after 24 hours;
password-reset links expire after 1 hour; sessions expire after 7 days. One-time
tokens are stored as hashes, and password reset revokes active sessions.
Password-reset requests use a generic response whether or not an account exists.

Registration is limited to 5 requests per client IP per hour, sign-in to 10 per
15 minutes, and verification/password-reset emails to 3/5 requests per IP per hour. SMTP settings
are configurable through environment variables. Local development uses Mailpit;
production must configure an approved SMTP sandbox or provider and use TLS, plus
a unique `RATE_LIMIT_SECRET` of at least 32 characters.

## Architecture

The API uses FastAPI, SQLAlchemy, Alembic, and PostgreSQL. Runtime settings are
loaded from environment variables; never commit `.env` or provider credentials.
Database models and their migrations will be added alongside the feature branches
that introduce them.
