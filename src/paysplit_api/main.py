from fastapi import FastAPI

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

app = FastAPI(
    title="PaySplit API",
    version="0.1.0",
    description="Backend API for PaySplit salary allocation.",
)
app.include_router(auth_router)
app.include_router(admin_router)
app.include_router(destinations_router)
app.include_router(profile_router)
app.include_router(kyc_router)
app.include_router(financial_eligibility_router)
app.include_router(salary_router)
app.include_router(split_rules_router)
app.include_router(split_execution_router)
app.include_router(history_router)
app.include_router(notifications_router)
app.include_router(health_router)
