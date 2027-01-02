from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel
from sqlalchemy import delete, func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.core.billing_rules import BILLING_RULE_PRESETS, billing_rule_registry, validate_billing_config
from app.core.cluster import cluster_manager
from app.core.log_storage import log_storage
from app.core.pricing import calculate_model_cost
from app.core.security import AuthPrincipal, record_admin_audit, require_perm, require_super_admin, validate_upstream_base_url_async
from app.db.database import engine, get_db
from app.db.models import AdminAuditLog, AuditLog, ProviderModel, QualityEvalRecord, ShadowCompareRecord
from app.schemas.api_schemas import LogCleanupRequest

maintenance_router = APIRouter(tags=["admin-maintenance"])


def _resolve_sqlite_db_path() -> Path | None:
    url = settings.omnigate_database_url
    if not url.startswith("sqlite"):
        return None
    raw = url.split("///", 1)[-1]
    if not raw or raw == ":memory:":
        return None
    p = Path(raw)
    return p if p.exists() else None


@maintenance_router.get("/maintenance/storage-info")
async def get_storage_info(
    principal: AuthPrincipal = Depends(require_perm("logs:read")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    if not principal.is_super_admin and principal.data_scope != "all":
        raise HTTPException(status_code=403, detail="权限不足：仅全局数据视野管理员可查看平台存储概览")
    audit_count = int((await db.scalar(select(func.count(AuditLog.id)))) or 0)
    admin_audit_count = (
        int((await db.scalar(select(func.count(AdminAuditLog.id)))) or 0)
        if principal.has_perm("admin_audit:read")
        else 0
    )
    oldest_audit = await db.scalar(select(func.min(AuditLog.created_at)))
    db_path = _resolve_sqlite_db_path()
    db_size_bytes = db_path.stat().st_size if db_path else 0
    ls_health = await log_storage.health_check()
    return {
        "audit_logs_count": audit_count,
        "admin_audit_logs_count": admin_audit_count,
        "oldest_audit_at": oldest_audit.isoformat() if oldest_audit else None,
        "db_size_bytes": db_size_bytes,
        "db_size_kb": round(db_size_bytes / 1024, 1),
        "log_storage": ls_health,
        "cluster": cluster_manager.get_status(),
        "archive_on_cleanup_default": log_storage.archive_on_cleanup,
        "capture_full_response": log_storage.capture_full_response,
    }


@maintenance_router.get("/maintenance/cleanup-preview")
async def preview_cleanup_expired_logs(
    retention_days: int = Query(default=30, ge=0, le=3650),
    include_admin_audit: bool = Query(default=False),
    archive_before_delete: bool | None = Query(default=None),
    principal: AuthPrincipal = Depends(require_super_admin),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """只读预估按保留天数清理历史日志的影响条数与归档行为（Dry-Run）。"""
    now_utc = datetime.now(timezone.utc)
    bounded_cutoff = now_utc if retention_days == 0 else (now_utc - timedelta(days=retention_days))

    audit_count = int(
        (await db.scalar(select(func.count(AuditLog.id)).where(AuditLog.created_at < bounded_cutoff))) or 0
    )
    quality_count = int(
        (await db.scalar(select(func.count(QualityEvalRecord.id)).where(QualityEvalRecord.created_at < bounded_cutoff))) or 0
    )
    shadow_count = int(
        (await db.scalar(select(func.count(ShadowCompareRecord.id)).where(ShadowCompareRecord.created_at < bounded_cutoff))) or 0
    )
    admin_audit_count = (
        int((await db.scalar(select(func.count(AdminAuditLog.id)).where(AdminAuditLog.created_at < bounded_cutoff))) or 0)
        if include_admin_audit
        else 0
    )

    should_archive = (
        log_storage.archive_on_cleanup
        if archive_before_delete is None
        else bool(archive_before_delete)
    )
    modes = log_storage.get_modes()
    will_archive = bool(should_archive and log_storage.blob_store.is_external)
    return {
        "retention_days": retention_days,
        "include_admin_audit": include_admin_audit,
        "clear_all": retention_days == 0,
        "cutoff_at": bounded_cutoff.isoformat(),
        "audit_logs_count": audit_count,
        "admin_audit_logs_count": admin_audit_count,
        "quality_eval_count": quality_count,
        "shadow_compare_count": shadow_count,
        "total_records_count": audit_count + admin_audit_count + quality_count + shadow_count,
        "will_archive": will_archive,
        "archive_on_cleanup_default": log_storage.archive_on_cleanup,
        "object_store_backend": modes.get("object", "inline"),
        "doc_store_backend": modes.get("document", "inline"),
        "will_cleanup_doc_store": bool(log_storage.doc_store.is_external),
    }


@maintenance_router.post("/maintenance/cleanup-logs")
async def cleanup_expired_logs(
    body: LogCleanupRequest,
    request: Request,
    principal: AuthPrincipal = Depends(require_super_admin),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """按保留天数安全清理历史代理审计日志与可选管理操作审计日志（支持清理前先归档至对象存储）。"""
    db_path = _resolve_sqlite_db_path()
    size_before = db_path.stat().st_size if db_path else 0

    now_utc = datetime.now(timezone.utc)
    cutoff = now_utc - timedelta(days=body.retention_days)
    # Even when retention_days == 0, bound both archive SELECT and DELETE by a fixed snapshot timestamp
    # so logs arriving concurrently during archive upload are never deleted unarchived!
    bounded_cutoff = now_utc if body.retention_days == 0 else cutoff

    should_archive = (
        log_storage.archive_on_cleanup
        if body.archive_before_delete is None
        else bool(body.archive_before_delete)
    )
    archive_result: dict[str, Any] = {"archived": False, "archive_uris": [], "counts": {}, "reason": "skipped"}
    if should_archive and log_storage.blob_store.is_external:
        try:
            archive_result = await log_storage.archive_expired(
                db,
                cutoff=bounded_cutoff,
                include_admin_audit=body.include_admin_audit,
            )
        except Exception as exc:
            raise HTTPException(
                status_code=500,
                detail=f"归档至对象存储失败，已中止清理以防数据丢失：{exc}",
            ) from exc

    res_audit = await db.execute(delete(AuditLog).where(AuditLog.created_at < bounded_cutoff))
    await db.execute(delete(QualityEvalRecord).where(QualityEvalRecord.created_at < bounded_cutoff))
    await db.execute(delete(ShadowCompareRecord).where(ShadowCompareRecord.created_at < bounded_cutoff))
    deleted_audit = int(res_audit.rowcount or 0)

    deleted_admin = 0
    if body.include_admin_audit:
        res_admin = await db.execute(delete(AdminAuditLog).where(AdminAuditLog.created_at < bounded_cutoff))
        deleted_admin = int(res_admin.rowcount or 0)

    await db.commit()
    deleted_doc_records = await log_storage.cleanup_document_store(bounded_cutoff)

    if body.optimize_db and settings.omnigate_database_url.startswith("sqlite"):
        try:
            await db.execute(text("PRAGMA optimize"))
            await db.commit()
            if ":memory:" not in settings.omnigate_database_url:
                async with engine.connect() as vconn:
                    vconn = await vconn.execution_options(isolation_level="AUTOCOMMIT")
                    await vconn.execute(text("VACUUM"))
        except Exception:
            pass

    archive_uris = archive_result.get("archive_uris") or []
    await record_admin_audit(
        db,
        principal,
        action="maintenance.cleanup_logs",
        resource_type="config",
        resource_name=f"保留 {body.retention_days} 天",
        detail=(
            f"deleted_audit={deleted_audit}, deleted_admin={deleted_admin}, "
            f"archived={len(archive_uris)} files"
        ),
        request=request,
    )

    size_after = db_path.stat().st_size if db_path else 0
    return {
        "ok": True,
        "retention_days": body.retention_days,
        "deleted_audit_logs": deleted_audit,
        "deleted_admin_audit_logs": deleted_admin,
        "deleted_doc_records": deleted_doc_records,
        "archived": bool(archive_result.get("archived")),
        "archive_uris": archive_uris,
        "db_size_before_kb": round(size_before / 1024, 1),
        "db_size_after_kb": round(size_after / 1024, 1),
    }


class LogStorageSettingsRequest(BaseModel):
    doc_store_backend: str = "inline"
    mongo_url: str = ""
    clear_mongo_url: bool = False
    mongo_db: str = "omnigate_logs"
    es_url: str = ""
    es_api_key: str = ""
    clear_es_api_key: bool = False
    es_index_prefix: str = "omnigate"
    doc_ttl_days: int = 30

    object_store_backend: str = "inline"
    object_local_dir: str = "./data/objects"
    s3_endpoint: str = ""
    s3_bucket: str = "omnigate-logs"
    s3_region: str = "us-east-1"
    s3_access_key: str = ""
    s3_secret_key: str = ""
    clear_s3_secret_key: bool = False
    s3_prefix: str = "omnigate"
    s3_addressing_style: str = "auto"

    archive_on_cleanup: bool = True
    capture_full_response: bool = False


@maintenance_router.get("/settings/log-storage")
async def get_log_storage_settings(
    principal: AuthPrincipal = Depends(require_super_admin),
) -> dict[str, Any]:
    return {
        "config": log_storage.get_public_config(),
        "health": await log_storage.health_check(),
    }


async def _validate_log_storage_urls(body: LogStorageSettingsRequest) -> None:
    if (body.doc_store_backend or "").strip().lower() == "elasticsearch" and (body.es_url or "").strip():
        await validate_upstream_base_url_async(body.es_url.strip(), "custom_openai")
    if (body.object_store_backend or "").strip().lower() == "s3" and (body.s3_endpoint or "").strip():
        await validate_upstream_base_url_async(body.s3_endpoint.strip(), "custom_openai")


@maintenance_router.post("/settings/log-storage/test")
async def test_log_storage_settings(
    body: LogStorageSettingsRequest,
    principal: AuthPrincipal = Depends(require_super_admin),
) -> dict[str, Any]:
    await _validate_log_storage_urls(body)
    try:
        return await log_storage.test_config(body.model_dump())
    except (ValueError, RuntimeError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@maintenance_router.put("/settings/log-storage")
async def update_log_storage_settings(
    body: LogStorageSettingsRequest,
    request: Request,
    principal: AuthPrincipal = Depends(require_super_admin),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    await _validate_log_storage_urls(body)
    try:
        saved = await log_storage.save_config(db, body.model_dump())
    except (ValueError, RuntimeError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    health = await log_storage.health_check()
    await cluster_manager.broadcast_reload("log_storage")
    await record_admin_audit(
        db,
        principal,
        action="settings.log_storage.update",
        resource_type="config",
        resource_name="log_storage_config",
        detail=(
            f"doc={saved['doc_store_backend']}, object={saved['object_store_backend']}, "
            f"archive={saved['archive_on_cleanup']}, full_resp={saved['capture_full_response']}"
        ),
        request=request,
    )
    return {"ok": True, "config": saved, "health": health}


class BillingRuleSimulateRequest(BaseModel):
    billing_mode: str = "token"
    billing_config: dict[str, Any] = {}
    price_in_per_1m: float = 2.0
    price_out_per_1m: float = 8.0
    price_cache_hit_per_1m: float = 0.5
    price_cache_write_per_1m: float = 0.0
    discount_rate: float = 1.0
    off_peak_enabled: bool = False
    off_peak_discount: float = 0.5
    simulate_off_peak: bool = False
    is_always_free: bool = False
    prompt_tokens: int = 0
    completion_tokens: int = 0
    cached_tokens: int = 0
    cache_write_tokens: int = 0
    request: dict[str, Any] = {}
    response: dict[str, Any] = {}
    ws: dict[str, Any] = {}
    ctx: dict[str, Any] = {}


@maintenance_router.get("/billing-rules/plugins")
async def list_billing_rule_plugins(
    principal: AuthPrincipal = Depends(require_perm("models:read")),
) -> dict[str, Any]:
    """返回所有已注册的内置与外部热加载计费规则插件，以及多模态厂商开箱预设模板。"""
    return {
        "plugins": billing_rule_registry.list_plugins(),
        "presets": BILLING_RULE_PRESETS,
    }


@maintenance_router.post("/billing-rules/simulate")
async def simulate_billing_rule(
    body: BillingRuleSimulateRequest,
    principal: AuthPrincipal = Depends(require_perm("models:read")),
) -> dict[str, Any]:
    """在线试算与校验多模态/插件计费规则：与网关真实计费共用同一套 calculate_model_cost 引擎，所见即所得。"""
    import json

    try:
        v_mode, v_cfg = validate_billing_config(body.billing_mode, body.billing_config)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=f"计费规则校验失败：{exc}") from exc

    dummy_pm = ProviderModel(
        provider_id=0,
        model_name="simulator",
        upstream_model="simulator",
        price_in_per_1m=max(0.0, float(body.price_in_per_1m or 0.0)),
        price_out_per_1m=max(0.0, float(body.price_out_per_1m or 0.0)),
        price_cache_hit_per_1m=max(0.0, float(body.price_cache_hit_per_1m or 0.0)),
        price_cache_write_per_1m=max(0.0, float(body.price_cache_write_per_1m or 0.0)),
        discount_rate=max(0.0001, min(1.0, float(body.discount_rate or 1.0))),
        off_peak_enabled=bool(body.off_peak_enabled and body.simulate_off_peak),
        off_peak_mode="off_peak",
        off_peak_rules_json='[{"days":[1,2,3,4,5,6,7],"start":"00:00","end":"24:00"}]'
        if (body.off_peak_enabled and body.simulate_off_peak)
        else "[]",
        off_peak_start="00:00",
        off_peak_end="24:00",
        off_peak_discount=max(0.0001, min(1.0, float(body.off_peak_discount or 0.5))),
        is_always_free=bool(body.is_always_free),
        billing_mode=v_mode,
        billing_config_json=json.dumps(v_cfg, ensure_ascii=False),
    )

    try:
        breakdown = calculate_model_cost(
            dummy_pm,
            prompt_tokens=max(0, int(body.prompt_tokens or 0)),
            completion_tokens=max(0, int(body.completion_tokens or 0)),
            cached_tokens=max(0, int(body.cached_tokens or 0)),
            cache_write_tokens=max(0, int(body.cache_write_tokens or 0)),
            billing_metrics=body.ctx or {},
            request_data=body.request or {},
            response_data=body.response or {},
            ws_data=body.ws or {},
        )
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"计费公式执行失败：{exc}") from exc

    return {
        "ok": True,
        "billing_mode": breakdown.billing_mode,
        "plugin_name": breakdown.plugin_name,
        "matched_tier": breakdown.matched_tier,
        "formula_used": breakdown.formula_used,
        "extracted_metrics": breakdown.extracted_metrics or {},
        "extracted_sources": breakdown.extracted_sources or {},
        "base_cost_cny": breakdown.base_cost_cny,
        "applied_discount": breakdown.applied_discount,
        "in_off_peak": breakdown.in_off_peak,
        "cost_cny": breakdown.cost_cny,
        "summary": breakdown.summary,
    }
