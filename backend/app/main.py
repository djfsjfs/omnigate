from __future__ import annotations

from contextlib import asynccontextmanager
import logging
from pathlib import Path
import time
import uuid

from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy import text

from app.api.admin import auth_router, router as admin_router
from app.api.protocols import router as protocols_router
from app.api.proxy import router as proxy_router
from app.config import settings
from app.core.alerts import alert_dispatcher
from app.core.errors import build_openai_error_response
from app.core.http_client import close_http_client
from app.core.metrics import metrics_collector
from app.core.plugin_engine import plugin_manager
from app.core.plugin_loader import load_external_plugins
from app.core.storage import get_storage_mode
from app.db.database import AsyncSessionLocal, engine, init_db
from app.db.seed import seed_initial_data
from app.plugins import register_builtin_plugins

logger = logging.getLogger("omnigate")


@asynccontextmanager
async def lifespan(_app: FastAPI):
    if (
        settings.omnigate_admin_auth_enabled
        and settings.omnigate_secret_key == "omnigate-dev-secret-change-me-in-prod-2026"
    ):
        logger.warning(
            "[OmniGate Security] OMNIGATE_SECRET_KEY is using the default dev secret; set a strong random secret in production."
        )
    register_builtin_plugins()
    load_external_plugins()
    await init_db()
    async with AsyncSessionLocal() as db:
        await seed_initial_data(db)
        await plugin_manager.sync_from_db(db)
        await alert_dispatcher.sync_enabled_count(db)
    try:
        yield
    finally:
        await close_http_client()
        await engine.dispose()


app = FastAPI(
    title="OmniGate — Plugin-Based AI Model Proxy Gateway",
    version="3.0.0",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origin_list,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.middleware("http")
async def observability_middleware(request: Request, call_next):
    req_id = request.headers.get("X-Request-Id") or f"req_{uuid.uuid4().hex[:12]}"
    t0 = time.monotonic()
    response = await call_next(request)
    elapsed_ms = round((time.monotonic() - t0) * 1000, 2)
    response.headers.setdefault("X-Request-Id", req_id)
    response.headers["X-Process-Time-Ms"] = str(elapsed_ms)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
    response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    response.headers.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
    if elapsed_ms >= 2000.0 and not request.url.path.startswith("/assets/"):
        logger.warning(
            "[OmniGate SlowRequest] req_id=%s method=%s path=%s status=%s elapsed_ms=%.1f",
            req_id,
            request.method,
            request.url.path,
            response.status_code,
            elapsed_ms,
        )
    return response


@app.exception_handler(RequestValidationError)
async def validation_exception_handler(request: Request, exc: RequestValidationError):
    if request.url.path.startswith("/v1/"):
        first = exc.errors()[0] if exc.errors() else {}
        loc = ".".join(str(x) for x in first.get("loc", []) if x != "body") or None
        msg = first.get("msg", "请求参数格式不合法")
        return build_openai_error_response(
            status_code=400,
            code="invalid_request",
            message=f"请求参数校验失败：{msg}" + (f"（字段: {loc}）" if loc else ""),
            param=loc,
            source="gateway",
        )
    return JSONResponse(status_code=422, content={"detail": exc.errors()})


@app.exception_handler(HTTPException)
async def http_exception_handler(request: Request, exc: HTTPException):
    if request.url.path.startswith("/v1/"):
        return build_openai_error_response(
            status_code=exc.status_code,
            code=f"http_{exc.status_code}",
            message=str(exc.detail),
            source="gateway",
        )
    return JSONResponse(status_code=exc.status_code, content={"detail": exc.detail})


@app.exception_handler(Exception)
async def unhandled_exception_handler(request: Request, exc: Exception):
    if request.url.path.startswith("/v1/"):
        return build_openai_error_response(
            status_code=500,
            code="internal_server_error",
            message=f"网关内部异常：{exc}",
            source="gateway",
        )
    return JSONResponse(status_code=500, content={"detail": str(exc)})


@app.get("/health")
async def health() -> dict[str, str]:
    return {
        "status": "ok",
        "service": settings.omnigate_app_name,
        "storage_backend": get_storage_mode(),
    }


@app.get("/health/ready")
async def health_ready() -> JSONResponse:
    checks: dict[str, str] = {"database": "ok", "storage": get_storage_mode()}
    ok = True
    try:
        async with AsyncSessionLocal() as db:
            await db.execute(text("SELECT 1"))
    except Exception as exc:
        checks["database"] = f"error: {exc}"
        ok = False

    if get_storage_mode() == "redis" and settings.omnigate_redis_url:
        try:
            import redis.asyncio as aioredis

            client = aioredis.from_url(settings.omnigate_redis_url, decode_responses=True)
            try:
                await client.ping()
                checks["redis"] = "ok"
            finally:
                await client.aclose()
        except Exception as exc:
            checks["redis"] = f"error: {exc}"
            ok = False

    return JSONResponse(
        status_code=200 if ok else 503,
        content={"status": "ready" if ok else "degraded", "service": settings.omnigate_app_name, "checks": checks},
    )


@app.get("/metrics")
async def prometheus_metrics() -> PlainTextResponse:
    return PlainTextResponse(
        content=metrics_collector.render_prometheus(),
        media_type="text/plain; version=0.0.4; charset=utf-8",
    )


app.include_router(proxy_router)
app.include_router(protocols_router)
app.include_router(auth_router)
app.include_router(admin_router)

# Serve built Vue 3 frontend automatically if frontend/dist exists
_dist_dir = Path(__file__).resolve().parents[2] / "frontend" / "dist"
if _dist_dir.exists():
    app.mount("/", StaticFiles(directory=str(_dist_dir), html=True), name="frontend")
