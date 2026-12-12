from fastapi import FastAPI

from paysplit_api.health import router as health_router

app = FastAPI(
    title="PaySplit API",
    version="0.1.0",
    description="Backend API for PaySplit salary allocation.",
)
app.include_router(health_router)
