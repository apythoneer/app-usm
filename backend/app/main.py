"""
Unified Storage Monitoring v3 — FastAPI entry point.
"""

import logging
import os
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.core.config import get_settings
from app.core.auth import require_admin_for_writes, router as auth_router
from app.core.utc_response import UtcJSONResponse
from app.api.v1.router import router as api_v1_router
from app.api.ext.router import router as ext_api_router
from app.collectors.scheduler import build_scheduler
from app.db.session import test_connection, init_database

settings = get_settings()

# ------------------------------------------------------------------ logging
log_dir = settings.log_dir
os.makedirs(log_dir, exist_ok=True)

logging.basicConfig(
    level=logging.DEBUG if settings.debug else logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    handlers=[
        logging.StreamHandler(),
        logging.FileHandler(os.path.join(log_dir, "usm_backend.log")),
    ],
)
logger = logging.getLogger("usm")


# ------------------------------------------------------------------ lifespan
@asynccontextmanager
async def lifespan(app: FastAPI):
    """Start scheduler on startup, shut it down on exit."""
    logger.info(f"Starting {settings.app_name} v{settings.app_version}")

    # A placeholder signing secret must never reach production — once auth lands,
    # forged JWTs would be trivial. Hard-fail on boot unless in debug. (Both the
    # config default and the compose default start with "CHANGE_ME".)
    if not settings.debug and settings.secret_key.startswith("CHANGE_ME"):
        raise RuntimeError(
            "SECRET_KEY is still the placeholder. Set a real SECRET_KEY "
            "(e.g. `openssl rand -hex 32`) in the environment before production, "
            "or set DEBUG=true for local development."
        )

    # Say clearly whether admin writes are possible. Never fatal: a missing token
    # only refuses writes (503); reads must keep working.
    from fastapi.concurrency import run_in_threadpool
    from app.core.auth import log_admin_token_status
    try:
        await run_in_threadpool(log_admin_token_status)
    except Exception as e:
        logger.error(f"Admin token status check failed ({type(e).__name__}); writes will be refused")

    db_ok = test_connection()
    logger.info(f"Database connection: {'OK' if db_ok else 'FAILED'}")

    if db_ok:
        # Schema creation/migration is owned by the collector role (a single
        # process). The API container now runs MULTIPLE uvicorn workers, so if each
        # ran init_database() they would race the same ALTERs on startup. The
        # collector runs migrations; API workers just consume the ready schema.
        if settings.run_scheduler:
            init_database()
            # Materialise the chatbot data dictionary (additive; non-fatal).
            try:
                from app.services.dictionary import seed_dictionary
                seed_dictionary()
            except Exception as e:
                logger.warning(f"usm_dictionary seed skipped (non-fatal): {e}")
        from app.api.v1.settings import load_persisted_settings
        try:
            load_persisted_settings()
        except Exception as e:
            logger.warning(f"load_persisted_settings skipped (schema not ready yet?): {e}")

    # Initialize SQLite read cache
    from app.db.cache import init_cache
    try:
        init_cache()
    except Exception as e:
        logger.warning(f"SQLite cache init failed (non-fatal): {e}")

    # Only the collector-role process runs the scheduler. An API-only process
    # (RUN_SCHEDULER=false) skips it entirely, so it can run multiple uvicorn
    # workers without every worker duplicating collection.
    scheduler = None
    if settings.run_scheduler:
        scheduler = build_scheduler()
        # Keep the Teams webhook current in this process: a URL saved in Settings
        # reaches the collectors within a minute, no restart (app_settings, 60s cache).
        from app.services.notification import refresh_teams_webhook_url
        scheduler.add_job(refresh_teams_webhook_url, "interval", seconds=60,
                          id="teams_webhook_refresh", replace_existing=True,
                          max_instances=1, coalesce=True)
        scheduler.start()
        app.state.scheduler = scheduler
        logger.info("Scheduler STARTED (RUN_SCHEDULER=true)")
    else:
        logger.info("Scheduler DISABLED (RUN_SCHEDULER=false) — API-only role")

    yield

    if scheduler is not None:
        logger.info("Shutting down scheduler...")
        scheduler.shutdown(wait=False)


# ------------------------------------------------------------------ app
app = FastAPI(
    title=settings.app_name,
    version=settings.app_version,
    description=(
        "ORBITS (Observability & Reporting for Backup, Infrastructure, Telemetry & Storage) — vendor-agnostic monitoring for "
        "Pure Storage, NetApp, Commvault and more."
    ),
    # Swagger/ReDoc are a self-documenting map of every (unauthenticated) mutating
    # endpoint. Expose them only in debug; hide them in production until auth lands.
    docs_url="/docs" if settings.debug else None,
    redoc_url="/redoc" if settings.debug else None,
    openapi_url="/openapi.json" if settings.debug else None,
    lifespan=lifespan,
    # Every JSON response emits date-times as ISO-8601 UTC with Z (app/core/utc_response.py):
    # stored timestamps are naive UTC, which browsers would otherwise read as local time.
    default_response_class=UtcJSONResponse,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Every POST/PUT/PATCH/DELETE under /api/v1 needs the admin token, except the
# few read-like/end-user routes in app.core.auth.OPEN_WRITES. Wired here, once,
# so a new write route is protected by default. GETs are never checked.
app.include_router(
    api_v1_router,
    prefix=settings.api_v1_prefix,
    dependencies=[Depends(require_admin_for_writes)],
)
# GET /api/v1/auth/check — validates a presented admin token (no side effects).
app.include_router(auth_router, prefix=settings.api_v1_prefix)
# External partner API — token-authenticated, read-only (own /api/ext/v1 prefix).
app.include_router(ext_api_router)


# ------------------------------------------------------------------ health
@app.get("/ping", tags=["health"])
async def ping():
    """Lightweight liveness probe (event loop only, no DB)."""
    return {"ok": True}


@app.get("/health/ready", tags=["health"])
async def ready():
    """Readiness probe for the Docker healthcheck + autoheal.

    Exercises the DB with a real SELECT 1 (offloaded to a thread). If the worker's
    DB path is wedged this hangs, the healthcheck's curl --max-time trips, and the
    container is marked unhealthy so autoheal can restart it. /ping stays green in
    that state, which is exactly why the wedge went unnoticed before.
    """
    from fastapi.concurrency import run_in_threadpool
    from fastapi.responses import JSONResponse
    try:
        ok = await run_in_threadpool(test_connection)
    except Exception:
        ok = False
    if ok:
        return {"ready": True}
    return JSONResponse(status_code=503, content={"ready": False})


@app.get("/health", tags=["health"])
async def health():
    """Deep health check — includes DB and collector status (may be slow if KeePass is unavailable)."""
    from app.collectors.registry import CollectorRegistry
    from fastapi.concurrency import run_in_threadpool

    from app.services.keepass import cache_summary

    db_ok = await run_in_threadpool(test_connection)

    # SQLite cache stats
    try:
        from app.db.cache import cache_stats
        sqlite_cache = cache_stats()
    except Exception:
        sqlite_cache = {}

    return {
        "status": "healthy" if db_ok else "degraded",
        "version": settings.app_version,
        "database": db_ok,
        "sqlite_cache": sqlite_cache,
        "collectors": CollectorRegistry.summary(),
        "credential_cache": cache_summary(),
    }
