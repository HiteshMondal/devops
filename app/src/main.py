"""Application entrypoint — Deploy Hub.

Run with: uvicorn src.main:app --host 0.0.0.0 --port $APP_PORT
(this is exactly what the Dockerfile's CMD does).
"""
import logging
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from . import nosql
from .circuit_breaker import CircuitOpenError
from .config import config
from .database import get_session, init_db
from .deployer import get_backend
from .deps import db_session  # noqa: F401  (re-exported: tests override it via src.main)
from .metrics import PrometheusMiddleware, metrics_response
from .middleware import RequestContextLogMiddleware
from .proxy import close_client
from .routes_auth import router as auth_router
from .routes_deploy import apps_router
from .routes_deploy import router as deploy_router

logger = logging.getLogger("uvicorn.error")

app = FastAPI(title=config.APP_NAME)
app.add_middleware(PrometheusMiddleware)
app.add_middleware(RequestContextLogMiddleware)


@app.middleware("http")
async def security_headers(request: Request, call_next):
    response = await call_next(request)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "same-origin")
    # setdefault: proxied apps set their own CSP (sandbox) and keep it.
    if request.url.path not in ("/docs", "/redoc"):   # Swagger loads scripts from a CDN
        response.headers.setdefault(
            "Content-Security-Policy",
            "default-src 'self'; style-src 'self' 'unsafe-inline'; "
            "img-src 'self' data:; frame-ancestors 'none'",
        )
    return response


STATIC_DIR = Path(__file__).parent / "static"
app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

app.include_router(auth_router)
app.include_router(deploy_router)
app.include_router(apps_router)

def _check_jwt_secret() -> None:
    secret = config.JWT_SECRET
    if secret and not secret.startswith("$(") and len(secret) >= 16:
        return
    msg = "JWT_SECRET is empty, too short, or an unexpanded shell placeholder"
    if config.APP_ENV == "production":
        raise RuntimeError(msg)
    logger.warning(msg)



@app.on_event("startup")
def on_startup():
    _check_jwt_secret()
    init_db()
    logger.info("NoSQL status: %s", nosql.health())
    try:
        backend = get_backend()
        logger.info("Deploy backend %s: %s", backend.name, backend.check().detail)
    except Exception as exc:  # noqa: BLE001 — never block startup on this
        logger.warning("Deploy backend check failed: %s", exc)


@app.on_event("shutdown")
async def on_shutdown():
    await close_client()


@app.get("/", include_in_schema=False)
def index():
    return FileResponse(
        STATIC_DIR / "index.html", media_type="text/html",
        headers={"Cache-Control": "no-cache"},
    )


# Health / config / metrics — identical contract to the previous app

@app.get("/health")
@app.get("/api/v1/health")
def health():
    """Liveness probe — deliberately no dependency checks."""
    return {"status": "ok", "app": config.APP_NAME, "env": config.APP_ENV}


@app.get("/ready")
@app.get("/api/v1/ready")
def readiness():
    """Readiness probe — confirms the application can reach the database."""
    checks = {"database": "unreachable"}
    overall_ok = False
    try:
        with get_session() as session:
            session.execute(text("SELECT 1"))
        checks["database"] = "ok"
        overall_ok = True
    except (SQLAlchemyError, RuntimeError, CircuitOpenError) as exc:
        logger.warning("Readiness DB check failed: %s", exc)

    return JSONResponse(
        status_code=200 if overall_ok else 503,
        content={"status": "ready" if overall_ok else "not_ready", "checks": checks},
    )


@app.get("/config")
@app.get("/api/v1/config")
def get_config():
    """Non-sensitive runtime configuration (secrets are never returned)."""
    return {
        "app_name": config.APP_NAME,
        "app_env": config.APP_ENV,
        "app_port": config.APP_PORT,
        "log_level": config.LOG_LEVEL,
    }


@app.get("/metrics")
def metrics():
    return metrics_response()


@app.exception_handler(CircuitOpenError)
async def circuit_open_handler(request, exc):
    return JSONResponse(
        status_code=503,
        content={"status": "unavailable", "detail": str(exc)},
    )