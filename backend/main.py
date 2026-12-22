"""
Saundarya Beauty Care & Academy — Production Backend
FastAPI + Oracle DB

Run:
  uvicorn backend.main:app --host 0.0.0.0 --port 8000 --workers 2
"""
import asyncio
import logging
import os
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request, HTTPException
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.trustedhost import TrustedHostMiddleware
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse, JSONResponse

from backend.core.config import settings
import oracledb

from backend.core.database import init_pool, close_pool, is_db_timeout, get_connection
from backend.middleware.security import SecurityMiddleware
from backend.routers.auth import router as auth_router
from backend.routers.clients import router as clients_router
from backend.routers.entries import router as entries_router
from backend.routers.wa_templates import router as wa_templates_router
from backend.routers.main_routers import (
    appt_router, staff_router, att_router, bridal_router,
    dash_router, revenue_router, reports_router, salary_router,
    svc_router, inquiry_router    # ← add inquiry_router here
)
from backend.routers.adms_router import adms_router, log_adms_config
from backend.routers.auth import log_section_pw_config
from backend.services.scheduler import start_scheduler, stop_scheduler

# ── Logging ───────────────────────────────────────────────
logging.basicConfig(
    level=logging.INFO if not settings.DEBUG else logging.DEBUG,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger(__name__)


# ── Lifespan ──────────────────────────────────────────────
@asynccontextmanager
async def lifespan(app: FastAPI):
    logger.info("Starting Saundarya backend...")
    await init_pool()
    log_adms_config()
    log_section_pw_config()
    # Create PDF temp dir
    os.makedirs(settings.PDF_DIR, exist_ok=True)
    # Create admin-uploaded files dir (service booklet PDF, etc.)
    os.makedirs(settings.UPLOAD_DIR, exist_ok=True)
    # WhatsApp winback / membership-expiry reminders — daily in-process job
    start_scheduler()
    logger.info("Ready.")
    yield
    stop_scheduler()
    await close_pool()
    logger.info("Shutdown complete.")


# ── App ───────────────────────────────────────────────────
app = FastAPI(
    title=settings.APP_NAME,
    version=settings.APP_VERSION,
    docs_url="/api/docs" if settings.DEBUG else None,
    redoc_url="/api/redoc" if settings.DEBUG else None,
    openapi_url="/api/openapi.json" if settings.DEBUG else None,
    lifespan=lifespan,
)

# ── CORS ──────────────────────────────────────────────────
allowed_origins = [o.strip() for o in settings.ALLOWED_ORIGINS.split(",") if o.strip()]
app.add_middleware(
    CORSMiddleware,
    allow_origins=allowed_origins,
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type", "X-Request-ID"],
    expose_headers=["X-Request-ID", "Content-Disposition"],
)

# ── Trusted Hosts (production) ────────────────────────────
if settings.ENV == "production":
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=["yourdomain.com", "www.yourdomain.com"])

# ── Security Middleware ───────────────────────────────────
app.add_middleware(SecurityMiddleware)

# ── API Routers ───────────────────────────────────────────
API_PREFIX = "/api/v1"

app.include_router(auth_router,     prefix=API_PREFIX)
app.include_router(dash_router,     prefix=API_PREFIX)
app.include_router(clients_router,  prefix=API_PREFIX)
app.include_router(entries_router,  prefix=API_PREFIX)
app.include_router(appt_router,     prefix=API_PREFIX)
app.include_router(staff_router,    prefix=API_PREFIX)
app.include_router(att_router,      prefix=API_PREFIX)
app.include_router(bridal_router,   prefix=API_PREFIX)
app.include_router(revenue_router,  prefix=API_PREFIX)
app.include_router(reports_router,  prefix=API_PREFIX)
app.include_router(salary_router,   prefix=API_PREFIX)
app.include_router(svc_router,      prefix=API_PREFIX)
app.include_router(inquiry_router, prefix=API_PREFIX)
app.include_router(wa_templates_router, prefix=API_PREFIX)

# ADMS push receiver — the fingerprint machine calls these /iclock/...
# paths directly, fixed by its own firmware, so no /api/v1 prefix here.
app.include_router(adms_router)

# ── Health check ──────────────────────────────────────────
HEALTH_DB_TIMEOUT_S = 3.0


async def _db_responds() -> bool:
    """SELECT 1 FROM dual through the shared pool. False if it errors, or if
    getting a connection plus the query take longer than HEALTH_DB_TIMEOUT_S
    (a stuck pool or a hung database both count as down)."""
    async def probe():
        async with get_connection(call_timeout_ms=int(HEALTH_DB_TIMEOUT_S * 1000)) as conn:
            cur = conn.cursor()
            await cur.execute("SELECT 1 FROM dual")
            return (await cur.fetchone()) == (1,)
    try:
        return await asyncio.wait_for(probe(), timeout=HEALTH_DB_TIMEOUT_S)
    except Exception as e:
        logger.error(f"Health check: database not responding: {type(e).__name__}: {e}")
        return False


@app.get("/api/health")
async def health():
    db_ok = await _db_responds()
    body = {"status": "ok" if db_ok else "error", "version": settings.APP_VERSION,
            "env": settings.ENV, "db": "ok" if db_ok else "error"}
    return JSONResponse(status_code=200 if db_ok else 503, content=body)


# ── Serve Frontend (SPA) ──────────────────────────────────
FRONTEND_DIR = os.path.join(os.path.dirname(__file__), "..", "frontend")

if os.path.exists(FRONTEND_DIR):
    app.mount("/static", StaticFiles(directory=FRONTEND_DIR), name="static")

    @app.get("/", include_in_schema=False)
    @app.get("/{full_path:path}", include_in_schema=False)
    async def serve_frontend(full_path: str = "", request: Request = None):
        # Don't intercept API routes
        if full_path.startswith("api/"):
            raise HTTPException(status_code=404)
        index_file = os.path.join(FRONTEND_DIR, "index.html")
        if os.path.exists(index_file):
            # No Cache-Control here means browsers fall back to heuristic
            # caching based on Last-Modified, which can hold onto a stale
            # copy of this file for a surprisingly long time after a
            # deploy — every fix pushed to it would need a manual hard
            # refresh to actually show up. Force revalidation on every
            # load instead: the browser still reuses its cached bytes via
            # a 304 when nothing changed, but always checks first.
            return FileResponse(index_file, headers={"Cache-Control": "no-cache, must-revalidate"})
        raise HTTPException(status_code=404, detail="Frontend not found")


# ── Global error handlers ─────────────────────────────────
@app.exception_handler(RequestValidationError)
async def validation_exception_handler(request: Request, exc: RequestValidationError):
    # Log only which fields failed, never the body or the values (they can
    # hold passwords, phone numbers, amounts). The answer below is unchanged.
    fields = sorted({".".join(str(p) for p in e.get("loc", ())) for e in exc.errors()})
    logger.error(f"422 Validation error on {request.method} {request.url.path}: fields {fields}")
    return JSONResponse(
        status_code=422,
        content={"detail": exc.errors(), "body": str(exc.body)[:200] if hasattr(exc, 'body') else None},
    )

@app.exception_handler(HTTPException)
async def http_exception_handler(request: Request, exc: HTTPException):
    return JSONResponse(
        status_code=exc.status_code,
        content={"detail": exc.detail, "status": exc.status_code},
    )


@app.exception_handler(oracledb.Error)
async def db_exception_handler(request: Request, exc: oracledb.Error):
    # A pool-wait or call timeout gets a clear, retryable 503 instead of a
    # hang. Every other database error keeps the existing generic 500.
    if is_db_timeout(exc):
        logger.error(f"DB timeout on {request.method} {request.url.path}: {exc}")
        return JSONResponse(
            status_code=503,
            content={"detail": "The database is busy right now. Please wait a moment and try again.", "status": 503},
        )
    logger.error(f"Unhandled exception: {exc}", exc_info=True)
    return JSONResponse(
        status_code=500,
        content={"detail": "Internal server error"},
    )


@app.exception_handler(Exception)
async def generic_exception_handler(request: Request, exc: Exception):
    logger.error(f"Unhandled exception: {exc}", exc_info=True)
    return JSONResponse(
        status_code=500,
        content={"detail": "Internal server error"},
    )
