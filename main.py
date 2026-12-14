from contextlib import asynccontextmanager

from fastapi import FastAPI, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from app.core.config import settings
from app.core.firebase import get_firebase_init_error, init_firebase, is_firebase_active
from app.api import (
    auth,
    contacts,
    transactions,
    ledger,
    import_stmt,
    repayments,
    reports,
    reminders,
    groups,
    ai,
    calendar,
    circles,
    sources,
    goals,
    receipts,
    budgets,
    subscriptions,
    emis,
    detection,
)


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_firebase()
    yield


app = FastAPI(
    title="HisabPay API",
    description="Intelligent Personal Money Ledger & UPI Transaction Tracker Backend",
    version=settings.VERSION,
    debug=settings.DEBUG,
    lifespan=lifespan,
)

# CORS Middleware
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.CORS_ORIGINS,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Include Routers
app.include_router(auth.router, prefix="/api")
app.include_router(contacts.router, prefix="/api")
app.include_router(transactions.router, prefix="/api")
app.include_router(ledger.router, prefix="/api")
app.include_router(import_stmt.router, prefix="/api")
app.include_router(repayments.router, prefix="/api")
app.include_router(reports.router, prefix="/api")
app.include_router(reminders.router, prefix="/api")
app.include_router(groups.router, prefix="/api")
app.include_router(ai.router, prefix="/api")
app.include_router(calendar.router, prefix="/api")
app.include_router(circles.router, prefix="/api")
app.include_router(sources.router, prefix="/api")
app.include_router(goals.router, prefix="/api")
app.include_router(receipts.router, prefix="/api")
app.include_router(budgets.router, prefix="/api")
app.include_router(subscriptions.router, prefix="/api")
app.include_router(emis.router, prefix="/api")
app.include_router(detection.router, prefix="/api")


@app.get("/")
def root():
    return {
        "app": "HisabPay Backend API",
        "version": settings.VERSION,
        "status": "online" if is_firebase_active() else "degraded",
        "firestore": "connected" if is_firebase_active() else "unavailable",
        "docs_url": "/docs",
    }


@app.get("/health")
def healthcheck():
    firebase_ready = is_firebase_active()
    if settings.ENVIRONMENT.lower() in {"production", "prod"} and not firebase_ready:
        payload = {"status": "unhealthy", "firestore": "unavailable"}
        detail = get_firebase_init_error()
        if detail:
            payload["detail"] = detail
        return JSONResponse(status_code=503, content=payload)
    return {
        "status": "ok",
        "firestore": "connected" if firebase_ready else "local-development",
    }


@app.get("/favicon.ico", include_in_schema=False)
@app.get("/favicon.png", include_in_schema=False)
def favicon():
    return Response(status_code=204)


if __name__ == "__main__":
    import uvicorn
    uvicorn.run("main:app", host=settings.HOST, port=settings.PORT, reload=settings.DEBUG)
