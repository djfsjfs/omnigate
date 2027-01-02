from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import hmac
import logging
from pathlib import Path
import re
import time
from typing import Any
import uuid

from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.admin import auth_router, router as admin_router
from app.api.enterprise import enterprise_public_router, enterprise_router, mcp_proxy_router
from app.api.governance_v2 import batches_public_router, governance_v2_router
from app.api.protocols import router as protocols_router
from app.api.protocols_ext import ext_protocols_router
from app.api.proxy import router as proxy_router
from app.api.realtime_ws import realtime_router
from app.config import settings
from app.core.alerts import alert_dispatcher
from app.core.circuit_breaker import circuit_breakers
from app.core.cluster import cluster_manager
from app.core.errors import build_openai_error_response
from app.core.http_client import close_http_client
from app.core.log_storage import log_storage
from app.core.metrics import metrics_collector
from app.core.otel_exporter import otel_exporter
from app.core.plugin_engine import plugin_manager
from app.core.plugin_loader import load_external_plugins, sync_external_plugins_from_db
from app.core.quality_judge import quality_judge
from app.core.replay_capture import replay_capture
from app.core.security import get_current_principal
from app.core.storage import get_storage_mode
from app.core.async_task_reconciler import run_async_task_reconciler_loop
from app.core.sunset_notifier import run_sunset_scheduler_loop
from app.db.database import AsyncSessionLocal, engine, get_db, init_db
from app.db.seed import seed_initial_data
from app.plugins import register_builtin_plugins

logger = logging.getLogger("omnigate")


class _JsonLogFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        import json as _json
        from datetime import datetime, timezone

        payload: dict[str, Any] = {
            "ts": datetime.fromtimestamp(record.created, tz=timezone.utc).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        if record.exc_info:
            payload["exc_info"] = self.formatException(record.exc_info)
        return _json.dumps(payload, ensure_ascii=False)


def _configure_runtime_logging() -> None:
    if (settings.omnigate_runtime_log_format or "text").strip().lower() != "json":
        return
    root = logging.getLogger()
    formatter = _JsonLogFormatter()
    if not root.handlers:
        handler = logging.StreamHandler()
        handler.setFormatter(formatter)
        root.addHandler(handler)
    else:
        for h in root.handlers:
            h.setFormatter(formatter)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    _configure_runtime_logging()
    if (
        settings.omnigate_admin_auth_enabled
        and settings.omnigate_secret_key == "omnigate-dev-secret-change-me-in-prod-2026"
    ):
        logger.warning(
            "[OmniGate Security] OMNIGATE_SECRET_KEY is using the default dev secret; set a strong random secret in production."
        )
    register_builtin_plugins()
    load_external_plugins()
    await cluster_manager.start()
    schema_lock_tok = (
        await cluster_manager.acquire_lock("db:init_schema", ttl_ms=30000)
        if cluster_manager.is_distributed
        else None
    )
    try:
        await init_db()
    finally:
        await cluster_manager.release_lock("db:init_schema", schema_lock_tok)
    await log_storage.initialize()
    from app.core.batch_runner import batch_runner

    async with AsyncSessionLocal() as db:
        await seed_initial_data(db)
        await sync_external_plugins_from_db(db)
        await plugin_manager.sync_from_db(db)
        await alert_dispatcher.sync_enabled_count(db)
        await otel_exporter.sync_from_db(db)
        await quality_judge.sync_from_db(db)
        await replay_capture.sync_from_db(db)
        await log_storage.sync_from_db(db)
    # Only reap orphaned jobs belonging to this node or with expired lease heartbeats (safe for multi-node rolling deploys)
    await batch_runner.reap_stale_leased_jobs(own_node_only=True)

    # Register cross-node config & control hot-sync handlers (active automatically when distributed)
    async def _reload_plugins(_payload: dict[str, Any]) -> None:
        async with AsyncSessionLocal() as sdb:
            await plugin_manager.sync_from_db(sdb)

    async def _reload_external_plugins(payload: dict[str, Any]) -> None:
        deleted_fname = str(payload.get("deleted") or "")
        async with AsyncSessionLocal() as sdb:
            await sync_external_plugins_from_db(sdb, deleted_filename=deleted_fname)
            await plugin_manager.sync_from_db(sdb)

    async def _reload_log_storage(_payload: dict[str, Any]) -> None:
        async with AsyncSessionLocal() as sdb:
            await log_storage.sync_from_db(sdb)

    async def _reload_otel(_payload: dict[str, Any]) -> None:
        async with AsyncSessionLocal() as sdb:
            await otel_exporter.sync_from_db(sdb)

    async def _reload_quality(_payload: dict[str, Any]) -> None:
        async with AsyncSessionLocal() as sdb:
            await quality_judge.sync_from_db(sdb)

    async def _reload_replay(_payload: dict[str, Any]) -> None:
        async with AsyncSessionLocal() as sdb:
            await replay_capture.sync_from_db(sdb)

    async def _reload_alerts(_payload: dict[str, Any]) -> None:
        async with AsyncSessionLocal() as sdb:
            await alert_dispatcher.sync_enabled_count(sdb)

    async def _reload_cache_clear(_payload: dict[str, Any]) -> None:
        from app.plugins import response_cache_plugin, semantic_cache_plugin

        await response_cache_plugin.clear_async()
        semantic_cache_plugin.clear()

    async def _reload_batch_cancel(payload: dict[str, Any]) -> None:
        bid = str(payload.get("batch_id") or "").strip()
        if bid:
            batch_runner.mark_cancelled(bid)

    async def _reload_circuit_breaker(payload: dict[str, Any]) -> None:
        circuit_breakers.apply_cluster_event(payload)

    cluster_manager.clear_reload_handlers()
    cluster_manager.register_reload_handler("plugins", _reload_plugins)
    cluster_manager.register_reload_handler("external_plugins", _reload_external_plugins)
    cluster_manager.register_reload_handler("log_storage", _reload_log_storage)
    cluster_manager.register_reload_handler("otel", _reload_otel)
    cluster_manager.register_reload_handler("quality", _reload_quality)
    cluster_manager.register_reload_handler("replay", _reload_replay)
    cluster_manager.register_reload_handler("alerts", _reload_alerts)
    cluster_manager.register_reload_handler("cache_clear", _reload_cache_clear)
    cluster_manager.register_reload_handler("batch_cancel", _reload_batch_cancel)
    cluster_manager.register_reload_handler("circuit_breaker", _reload_circuit_breaker)

    sunset_stop = asyncio.Event()
    sunset_task = asyncio.create_task(run_sunset_scheduler_loop(sunset_stop))
    async_reconciler_stop = asyncio.Event()
    async_reconciler_task = asyncio.create_task(run_async_task_reconciler_loop(async_reconciler_stop))
    try:
        yield
    finally:
        sunset_stop.set()
        sunset_task.cancel()
        async_reconciler_stop.set()
        async_reconciler_task.cancel()
        for bg_t in (sunset_task, async_reconciler_task):
            try:
                await bg_t
            except asyncio.CancelledError:
                pass
        # Drain detached billing/audit/telemetry/shadow tasks and stop running batch jobs before closing DB/HTTP pools
        from app.api.protocols import _DETACHED_FINALIZE_TASKS as _PROTO_FINALIZE_TASKS
        from app.api.protocols_ext import _DETACHED_EXT_FINALIZE_TASKS
        from app.api.proxy import _DETACHED_FINALIZE_TASKS as _PROXY_FINALIZE_TASKS
        from app.api.realtime_ws import _DETACHED_WS_FINALIZE_TASKS
        from app.core.batch_runner import batch_runner
        from app.plugins import rate_limit_plugin, response_cache_plugin
        from app.plugins.billing_audit import _SHADOW_TASKS as _BILLING_SHADOW_TASKS

        for bid, btask in list(batch_runner._tasks.items()):
            batch_runner.mark_cancelled(bid)
            if not btask.done():
                btask.cancel()
        pending_bg: list[asyncio.Task[object]] = [
            t
            for t in (
                list(_PROXY_FINALIZE_TASKS)
                + list(_PROTO_FINALIZE_TASKS)
                + list(_DETACHED_EXT_FINALIZE_TASKS)
                + list(_DETACHED_WS_FINALIZE_TASKS)
                + list(_BILLING_SHADOW_TASKS)
                + list(getattr(alert_dispatcher, "_bg_tasks", ()))
                + list(getattr(otel_exporter, "_bg_tasks", ()))
                + list(getattr(quality_judge, "_bg_tasks", ()))
                + list(batch_runner._tasks.values())
            )
            if not t.done()
        ]
        if pending_bg:
            done, still = await asyncio.wait(pending_bg, timeout=5.0)
            for t in still:
                t.cancel()
            if still:
                await asyncio.gather(*still, return_exceptions=True)
        for backend in (getattr(rate_limit_plugin, "_backend", None), getattr(response_cache_plugin, "_backend", None)):
            aclose_fn = getattr(backend, "aclose", None)
            if callable(aclose_fn):
                try:
                    await aclose_fn()
                except Exception:
                    pass
        await cluster_manager.stop()
        await log_storage.aclose()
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
    allow_credentials=("*" not in settings.cors_origin_list),
    allow_methods=["*"],
    allow_headers=["*"],
)

_SAFE_REQ_ID_RE = re.compile(r"^[A-Za-z0-9._:/-]{1,128}$")


def _safe_request_id(raw: str | None) -> str:
    candidate = (raw or "").strip()
    if candidate and _SAFE_REQ_ID_RE.match(candidate):
        return candidate
    return f"req_{uuid.uuid4().hex[:12]}"


@app.middleware("http")
async def observability_middleware(request: Request, call_next):
    req_id = _safe_request_id(request.headers.get("X-Request-Id"))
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


def _anthropic_err_json(status_code: int, message: str, headers: dict[str, str] | None = None) -> JSONResponse:
    err_type = {
        400: "invalid_request_error",
        401: "authentication_error",
        403: "permission_error",
        404: "not_found_error",
        429: "rate_limit_error",
        503: "overloaded_error",
    }.get(status_code, "api_error")
    return JSONResponse(
        status_code=status_code,
        content={"type": "error", "error": {"type": err_type, "message": message}},
        headers=headers or {},
    )


def _sanitize_validation_errors(obj: Any) -> Any:
    import math
    from fastapi.encoders import jsonable_encoder

    if isinstance(obj, float):
        return str(obj) if not math.isfinite(obj) else obj
    if isinstance(obj, (bytes, bytearray)):
        return obj.decode("utf-8", errors="replace")
    if isinstance(obj, dict):
        return {str(k): _sanitize_validation_errors(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple, set, frozenset)):
        return [_sanitize_validation_errors(v) for v in obj]
    if isinstance(obj, BaseException):
        return str(obj)
    try:
        return jsonable_encoder(obj)
    except Exception:
        return str(obj)


@app.exception_handler(RequestValidationError)
async def validation_exception_handler(request: Request, exc: RequestValidationError):
    if request.url.path.startswith("/v1/"):
        first = exc.errors()[0] if exc.errors() else {}
        loc = ".".join(str(x) for x in first.get("loc", []) if x != "body") or None
        msg = first.get("msg", "请求参数格式不合法")
        full_msg = f"请求参数校验失败：{msg}" + (f"（字段: {loc}）" if loc else "")
        if request.url.path == "/v1/messages":
            return _anthropic_err_json(400, full_msg)
        return build_openai_error_response(
            status_code=400,
            code="invalid_request",
            message=full_msg,
            param=loc,
            source="gateway",
        )
    return JSONResponse(status_code=422, content={"detail": _sanitize_validation_errors(exc.errors())})


@app.exception_handler(HTTPException)
async def http_exception_handler(request: Request, exc: HTTPException):
    fwd_headers = dict(exc.headers) if exc.headers else None
    if request.url.path.startswith("/v1/"):
        if request.url.path == "/v1/messages":
            return _anthropic_err_json(exc.status_code, str(exc.detail), headers=fwd_headers)
        return build_openai_error_response(
            status_code=exc.status_code,
            code=f"http_{exc.status_code}",
            message=str(exc.detail),
            source="gateway",
            extra_headers=fwd_headers,
        )
    return JSONResponse(status_code=exc.status_code, content={"detail": exc.detail}, headers=fwd_headers)


@app.exception_handler(Exception)
async def unhandled_exception_handler(request: Request, exc: Exception):
    req_id = _safe_request_id(request.headers.get("X-Request-Id"))
    logger.exception("[OmniGate UnhandledException] req_id=%s path=%s", req_id, request.url.path)
    detail_msg = f"网关内部异常：{exc}" if settings.omnigate_debug else f"网关内部服务异常，请联系管理员排查（Request-Id: {req_id}）"
    if request.url.path.startswith("/v1/"):
        if request.url.path == "/v1/messages":
            return _anthropic_err_json(500, detail_msg, headers={"X-OmniGate-Request-Id": req_id})
        return build_openai_error_response(
            status_code=500,
            code="internal_server_error",
            message=detail_msg,
            request_id=req_id,
            source="gateway",
        )
    return JSONResponse(status_code=500, content={"detail": detail_msg, "request_id": req_id})


@app.get("/health")
async def health() -> dict[str, Any]:
    return {
        "status": "ok",
        "service": settings.omnigate_app_name,
        "storage_backend": get_storage_mode(),
        "log_storage": log_storage.get_modes(),
        "cluster": cluster_manager.get_status(),
    }


@app.get("/health/ready")
async def health_ready() -> JSONResponse:
    checks: dict[str, str] = {"database": "ok", "storage": get_storage_mode()}
    ok = True
    try:
        async with AsyncSessionLocal() as db:
            await db.execute(text("SELECT 1"))
    except Exception as exc:
        logger.warning("[OmniGate ReadyCheck] database error: %s", exc)
        checks["database"] = f"error: {exc}" if settings.omnigate_debug else "unavailable"
        ok = False

    if get_storage_mode() == "redis" and settings.omnigate_redis_url:
        try:
            import redis.asyncio as aioredis

            client = aioredis.from_url(
                settings.omnigate_redis_url,
                decode_responses=True,
                socket_connect_timeout=2.0,
                socket_timeout=2.0,
            )
            try:
                await client.ping()
                checks["redis"] = "ok"
            finally:
                await client.aclose()
        except Exception as exc:
            logger.warning("[OmniGate ReadyCheck] redis error: %s", exc)
            checks["redis"] = f"error: {exc}" if settings.omnigate_debug else "unavailable"
            ok = False

    ls_health = await log_storage.health_check()
    doc_h = ls_health["document"]
    obj_h = ls_health["object"]
    checks["document_store"] = f"{doc_h['backend']}:{'ok' if doc_h['ok'] else 'unavailable'}"
    checks["object_store"] = f"{obj_h['backend']}:{'ok' if obj_h['ok'] else 'unavailable'}"
    if (log_storage.doc_store.is_external and not doc_h["ok"]) or (
        log_storage.blob_store.is_external and not obj_h["ok"]
    ):
        ok = False

    cl_health = await cluster_manager.health_check()
    checks["cluster"] = f"{cl_health.mode}:{cl_health.backend}:{'ok' if cl_health.ok else 'unavailable'}"
    if cluster_manager.is_distributed and not cl_health.ok:
        ok = False

    return JSONResponse(
        status_code=200 if ok else 503,
        content={
            "status": "ready" if ok else "degraded",
            "service": settings.omnigate_app_name,
            "checks": checks,
            "cluster_warnings": cl_health.warnings,
        },
    )


@app.get("/metrics")
async def prometheus_metrics(
    request: Request,
    authorization: str | None = Header(default=None),
    db: AsyncSession = Depends(get_db),
) -> PlainTextResponse:
    if settings.omnigate_admin_auth_enabled:
        metrics_token = (settings.omnigate_metrics_token or "").strip()
        bearer = authorization[7:].strip() if (authorization and authorization.lower().startswith("bearer ")) else ""
        if metrics_token and bearer and hmac.compare_digest(bearer, metrics_token):
            pass
        else:
            principal = await get_current_principal(request=request, authorization=authorization, db=db)
            if not (principal.is_super_admin or (principal.data_scope == "all" and principal.has_perm("overview:read"))):
                raise HTTPException(
                    status_code=403,
                    detail="权限不足：仅全局总览管理员或持 OMNIGATE_METRICS_TOKEN 可拉取 Prometheus 指标",
                )
    return PlainTextResponse(
        content=metrics_collector.render_prometheus(),
        media_type="text/plain; version=0.0.4; charset=utf-8",
    )


app.include_router(proxy_router)
app.include_router(batches_public_router)
app.include_router(protocols_router)
app.include_router(ext_protocols_router)
app.include_router(realtime_router)
app.include_router(auth_router)
app.include_router(enterprise_public_router)
app.include_router(admin_router)
app.include_router(enterprise_router)
app.include_router(governance_v2_router)
app.include_router(mcp_proxy_router)

# Serve built Vue 3 frontend automatically if frontend/dist exists
_dist_dir = Path(__file__).resolve().parents[2] / "frontend" / "dist"
if _dist_dir.exists():
    app.mount("/", StaticFiles(directory=str(_dist_dir), html=True), name="frontend")
