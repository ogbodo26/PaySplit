# PaySplit

PaySplit automatically routes confirmed salary payments into user-configured
Wallets and Beneficiaries. This repository contains the backend API.

## Local development

Requirements: Python 3.12+ and Docker Compose.

1. Copy `.env.example` to `.env` for local development.
2. Start PostgreSQL with `docker compose up -d db`.
3. Install the project and development dependencies:

   ```sh
   python -m venv .venv
   . .venv/bin/activate
   python -m pip install -e ".[dev]"
   ```

4. Start the API:

   ```sh
   uvicorn paysplit_api.main:app --reload
   ```

The API is available at `http://localhost:8000`; interactive OpenAPI docs are at
`http://localhost:8000/docs`. `GET /health` checks that the process is running,
and `GET /health/ready` also checks the PostgreSQL connection.

Run tests with `pytest` and lint with `ruff check .`.

## Architecture

The API uses FastAPI, SQLAlchemy, Alembic, and PostgreSQL. Runtime settings are
loaded from environment variables; never commit `.env` or provider credentials.
Database models and their migrations will be added alongside the feature branches
that introduce them.
