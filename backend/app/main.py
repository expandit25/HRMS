import os
import asyncio
import logging
from pathlib import Path
from contextlib import asynccontextmanager, suppress
from fastapi import FastAPI, Request, status, Depends
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.config import settings
from app.database import Base, engine, get_db, SessionLocal
from app.seed import seed_database
from app.services.attendance_service import AttendanceService
from app.services.event_service import broadcaster
from app.routers import (
    auth, attendance, leaves, employees, 
    analytics, reports, attachments, events, schedules, departments
)

logger = logging.getLogger("hrms.security")
logging.basicConfig(level=logging.INFO)

def _run_auto_checkout_sweep() -> list[dict]:
    """Run one synchronous auto-checkout sweep and extract SSE payloads before closing."""
    db = SessionLocal()
    db.expire_on_commit = False
    try:
        updated = AttendanceService.auto_checkout_overdue_records(db)
        return [
            {
                "employee_id": r.employee_id,
                "name": r.employee.name if r.employee else r.employee_id,
                "department": r.employee.department if r.employee else "",
                "time": r.check_out_timestamp.isoformat() if r.check_out_timestamp else None,
                "duration": r.recorded_working_duration,
                "auto_checkout": True,
            }
            for r in updated
        ]
    finally:
        db.close()

async def _auto_checkout_loop():
    """Periodically auto-checkout unclosed check-ins past 20:00 IST."""
    while True:
        try:
            events = await asyncio.to_thread(_run_auto_checkout_sweep)
            for payload in events:
                await broadcaster.broadcast("CHECK_OUT", payload)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.warning(f"Auto-checkout background sweep error: {e}")
        await asyncio.sleep(60)

@asynccontextmanager
async def lifespan(app: FastAPI):
    os.makedirs(settings.STORAGE_DIR, exist_ok=True)
    # Automatic DDL is only performed in development and testing.
    # Production databases rely on controlled versioned migrations.
    if settings.ENVIRONMENT != "production" and not os.getenv("TESTING"):
        try:
            Base.metadata.create_all(bind=engine)
            seed_database()
        except Exception as e:
            logger.warning(f"Development startup seed notice: {e}")
    scheduler_task = None
    if not os.getenv("TESTING"):
        scheduler_task = asyncio.create_task(_auto_checkout_loop())
    try:
        yield
    finally:
        if scheduler_task:
            scheduler_task.cancel()
            with suppress(asyncio.CancelledError):
                await scheduler_task

app = FastAPI(
    title="Expandit Attendance System",
    description="Attendance, analytics, and leave management system",
    version="1.0.0",
    lifespan=lifespan
)

# 1. Security Headers Middleware
@app.middleware("http")
async def add_security_headers(request: Request, call_next):
    response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["X-XSS-Protection"] = "1; mode=block"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    response.headers["Content-Security-Policy"] = (
        "default-src 'self'; "
        "img-src 'self' data: blob:; "
        "style-src 'self' 'unsafe-inline'; "
        "script-src 'self'; "
        "connect-src 'self' https:;"
    )
    if settings.ENVIRONMENT == "production":
        response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
    return response

# 2. CORS: explicitly list deployed frontend origins through ALLOWED_ORIGINS.
allowed_origins_env = os.getenv("ALLOWED_ORIGINS", "")
if allowed_origins_env:
    origins = [origin.strip().rstrip("/") for origin in allowed_origins_env.split(",") if origin.strip()]
elif settings.ENVIRONMENT == "production":
    origins = []
else:
    origins = [
        "http://localhost:5173",
        "http://localhost:3000",
        "http://127.0.0.1:5173",
        "http://127.0.0.1:3000",
    ]

# Explicit production frontend origins. Keeping these in code avoids a missing or
# stale Render environment variable locking users out of the login page.
production_frontend_origins = [
    "https://epandit-hrms.vercel.app",
    "https://hrms-frontend-peach.vercel.app",
]
origins = list(dict.fromkeys(origins + production_frontend_origins))

app.add_middleware(
    CORSMiddleware,
    allow_origins=origins,
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type", "Accept"],
)

# 3. Global Exception Handler to prevent credential/traceback leaks
@app.exception_handler(Exception)
async def global_exception_handler(request: Request, exc: Exception):
    logger.error(f"Internal server exception processing {request.method} {request.url.path}: {exc}", exc_info=True)
    if settings.ENVIRONMENT == "production":
        return JSONResponse(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            content={"detail": "An internal server error occurred. Please contact the system administrator."}
        )
    return JSONResponse(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        content={"detail": str(exc)}
    )

# Mount logo directory for branding access
logo_dir = Path(__file__).resolve().parent.parent.parent / "logo"
if logo_dir.exists():
    app.mount("/static/logo", StaticFiles(directory=str(logo_dir)), name="logo")

# Register Routers
app.include_router(auth.router)
app.include_router(attendance.router)
app.include_router(leaves.router)
app.include_router(employees.router)
app.include_router(analytics.router)
app.include_router(reports.router)
app.include_router(attachments.router)
app.include_router(events.router)
app.include_router(schedules.router)
app.include_router(departments.router)

@app.get("/api/health")
def health_check(db: Session = Depends(get_db)):
    """Liveness and database connectivity check for monitoring services."""
    try:
        db.execute(text("SELECT 1"))
    except Exception:
        return JSONResponse(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            content={"status": "unhealthy", "database": "unavailable"},
        )
    return {
        "status": "healthy",
        "database": "connected",
        "system": "Expandit Attendance Management System",
        "company": settings.COMPANY_NAME,
        "timezone": settings.COMPANY_TIMEZONE
    }
