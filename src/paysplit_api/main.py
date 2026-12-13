from fastapi import APIRouter, FastAPI

from paysplit_api.admin.router import router as admin_router
from paysplit_api.auth.router import router as auth_router
from paysplit_api.destinations.router import router as destinations_router
from paysplit_api.financial_eligibility import router as financial_eligibility_router
from paysplit_api.health import router as health_router
from paysplit_api.history.router import router as history_router
from paysplit_api.kyc.router import router as kyc_router
from paysplit_api.notifications.router import router as notifications_router
from paysplit_api.profile.router import router as profile_router
from paysplit_api.salary.router import router as salary_router
from paysplit_api.split_execution.router import router as split_execution_router
from paysplit_api.split_rules.router import router as split_rules_router

OPENAPI_TAGS = [
    {
        "name": "authentication",
        "description": (
            "Account registration, email verification, sign-in, session revocation, "
            "and password reset. Protected routes use the bearer token returned by login."
        ),
    },
    {
        "name": "profile",
        "description": (
            "Read and update the signed-in user's profile. Phone numbers are normalized "
            "to international format."
        ),
    },
    {
        "name": "identity verification",
        "description": (
            "Start and check hosted identity verification. Do not send BVN/NIN values "
            "to this API; submit identity evidence only in the provider-hosted flow."
        ),
    },
    {
        "name": "financial eligibility",
        "description": (
            "Check whether the user has passed the verification gate required for "
            "money-moving operations."
        ),
    },
    {
        "name": "Wallets",
        "description": (
            "Manage the authenticated user's internal Wallet destinations and read "
            "their ledger-derived balances. Monetary values use integer NGN kobo."
        ),
    },
    {
        "name": "Beneficiaries",
        "description": (
            "Manage the authenticated user's bank destinations. Account numbers are "
            "masked in responses; use three-digit bank codes and ten-digit account numbers."
        ),
    },
    {
        "name": "salary account",
        "description": (
            "Provision and inspect salary accounts and confirmed pay-ins. Incoming "
            "payments are confirmed by signed provider webhooks."
        ),
    },
    {
        "name": "Split rules",
        "description": (
            "Create and manage prioritized fixed-amount or percentage allocations. "
            "Rules are drafts until activated."
        ),
    },
    {
        "name": "Split previews",
        "description": (
            "Preview or inspect split executions. Manual Run Now requires an "
            "`Idempotency-Key`; previewing does not move funds."
        ),
    },
    {
        "name": "Transaction history",
        "description": (
            "Read owner-scoped ledger history and download PDF receipts or dated "
            "CSV/PDF statements."
        ),
    },
    {
        "name": "Notifications",
        "description": (
            "Read in-app notifications and update preferences for optional notices. "
            "Mandatory security and financial service notices cannot be disabled."
        ),
    },
    {
        "name": "administrator",
        "description": (
            "Administrative inspection and development/test-only sandbox pay-ins. "
            "Requires an authenticated user with the administrator role; all access "
            "is audited."
        ),
    },
    {
        "name": "health",
        "description": "Liveness and database readiness checks for deployment monitoring.",
    },
]

app = FastAPI(
    title="PaySplit API",
    version="0.1.0",
    description=(
        "Backend API for PaySplit salary allocation.\n\n"
        "### Authentication\n"
        "Unless an operation is explicitly a public authentication endpoint or a "
        "provider webhook, send `Authorization: Bearer <access_token>`. Use the "
        "Authorize control in Swagger UI to apply a session token to protected "
        "operations.\n\n"
        "### Money and dates\n"
        "Amounts are integer NGN kobo; never send floating-point currency values. "
        "Dates use ISO `YYYY-MM-DD`; timestamps are UTC.\n\n"
        "### Webhooks\n"
        "Provider callbacks are authenticated with provider signature headers, not "
        "user bearer tokens. Send the original provider payload unchanged.\n\n"
        "See the repository's API guide for workflow examples and operational details."
    ),
    openapi_tags=OPENAPI_TAGS,
    docs_url="/docs",
    redoc_url="/redoc",
    openapi_url="/openapi.json",
)
api_router = APIRouter(prefix="/api/v1")
api_router.include_router(auth_router)
api_router.include_router(admin_router)
api_router.include_router(destinations_router)
api_router.include_router(profile_router)
api_router.include_router(kyc_router)
api_router.include_router(financial_eligibility_router)
api_router.include_router(salary_router)
api_router.include_router(split_rules_router)
api_router.include_router(split_execution_router)
api_router.include_router(history_router)
api_router.include_router(notifications_router)

app.include_router(api_router)
app.include_router(health_router)
