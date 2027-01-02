from __future__ import annotations

from datetime import datetime, timezone
import json
import uuid
from typing import Any

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel, Field
from sqlalchemy import desc, func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.adaptive_router import adaptive_router
from app.core.batch_runner import batch_runner, serialize_batch_job, serialize_batch_job_async
from app.core.cluster import cluster_manager
from app.core.log_storage import log_storage
from app.core.config_snapshots import (
    compute_bundle_diff,
    create_config_snapshot,
    export_live_bundle,
    rollback_to_snapshot,
    serialize_snapshot,
)
from app.core.plugin_engine import plugin_manager
from app.core.reconciliation import preview_provider_reconciliation, serialize_invoice
from app.core.replay_capture import replay_capture
from app.core.security import (
    AuthPrincipal,
    extract_client_ip,
    get_current_principal,
    hash_app_key,
    mask_app_key,
    record_admin_audit,
    require_admin_auth,
    require_perm,
)
from app.db.database import get_db
from app.db.models import (
    AuditLog,
    BatchJob,
    ConfigSnapshot,
    EndUserQuota,
    PluginConfig,
    ProviderInvoiceRecord,
    ShadowCompareRecord,
    VirtualKey,
)
from app.plugins.auth_quota import _is_ip_allowed
from app.plugins.end_user_quota import atomic_reset_end_user_quota

governance_v2_router = APIRouter(
    prefix="/api",
    tags=["governance-v2"],
    dependencies=[Depends(require_admin_auth)],
)
batches_public_router = APIRouter(prefix="/v1", tags=["batches"])


async def _audit(
    db: AsyncSession,
    principal: AuthPrincipal | None,
    *,
    action: str,
    resource_type: str,
    resource_name: str = "",
    detail: Any = "",
    request: Request | None = None,
) -> None:
    d = json.dumps(detail, ensure_ascii=False) if isinstance(detail, (dict, list)) else str(detail)
    await record_admin_audit(
        db,
        principal,
        action=action,
        resource_type=resource_type,
        resource_name=resource_name,
        detail=d,
        request=request,
    )


# ---------------------------------------------------------------------------
# #1 Adaptive EWMA Latency & Health Routing Metrics
# ---------------------------------------------------------------------------


@governance_v2_router.get("/adaptive-routing/metrics")
async def get_adaptive_routing_metrics(
    _: AuthPrincipal = Depends(require_perm("plugins:read")),
) -> dict[str, Any]:
    return {"items": adaptive_router.snapshot()}


@governance_v2_router.post("/adaptive-routing/reset")
async def reset_adaptive_routing_metrics(
    request: Request,
    principal: AuthPrincipal = Depends(require_perm("plugins:write")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    _require_global_scope(principal, "重置全局动态路由指标")
    adaptive_router.reset()
    await _audit(db, principal, action="adaptive_routing.reset", resource_type="adaptive_routing", request=request)
    return {"ok": True}


# ---------------------------------------------------------------------------
# #2 Shadow Traffic Mirroring & Diff Report
# ---------------------------------------------------------------------------


async def _visible_key_filters_v2(db: AsyncSession, principal: AuthPrincipal) -> set[str] | None:
    if principal.is_super_admin or principal.data_scope == "all":
        return None
    all_vks = (await db.execute(select(VirtualKey))).scalars().all()
    allowed: set[str] = set()
    for vk in all_vks:
        if principal.can_access_app(vk):
            allowed.add(vk.key_value)
            if getattr(vk, "key_masked", None):
                allowed.add(vk.key_masked)
            allowed.add(mask_app_key(vk.key_value))
    return allowed


async def _visible_app_ids_v2(db: AsyncSession, principal: AuthPrincipal) -> set[int] | None:
    if principal.is_super_admin or principal.data_scope == "all":
        return None
    all_vks = (await db.execute(select(VirtualKey))).scalars().all()
    return {vk.id for vk in all_vks if principal.can_access_app(vk)}


def _require_global_scope(principal: AuthPrincipal, action_label: str = "此全局治理操作") -> None:
    if not principal.is_super_admin and principal.data_scope != "all":
        raise HTTPException(status_code=403, detail=f"权限不足：仅全局数据视野管理员可执行{action_label}")


class ShadowConfigUpdate(BaseModel):
    enabled: bool
    source_model: str = "chat-smart"
    target_model: str = "chat-fast"
    sample_rate: float = Field(default=0.1, ge=0.0, le=1.0, allow_inf_nan=False)


@governance_v2_router.get("/shadow-compares")
async def list_shadow_compares(
    limit: int = Query(default=40, ge=1, le=200),
    principal: AuthPrincipal = Depends(require_perm("logs:read")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    rf_row = await db.get(PluginConfig, "router_fallback")
    rf_cfg = json.loads(rf_row.config_json or "{}") if rf_row else {}
    raw_sr = rf_cfg.get("shadow_sample_rate")
    shadow_cfg = {
        "enabled": bool(rf_cfg.get("shadow_enabled", False)),
        "source_model": str(rf_cfg.get("shadow_source_model") or "chat-smart"),
        "target_model": str(rf_cfg.get("shadow_target_model") or "chat-fast"),
        "sample_rate": float(raw_sr) if raw_sr is not None else 0.1,
    }
    if not principal.is_super_admin and principal.data_scope != "all":
        return {"items": [], "by_pair": [], "config": shadow_cfg}
    rows = (
        await db.execute(
            select(ShadowCompareRecord)
            .order_by(desc(ShadowCompareRecord.created_at), desc(ShadowCompareRecord.id))
            .limit(limit)
        )
    ).scalars().all()
    agg_rows = (
        await db.execute(
            select(
                ShadowCompareRecord.primary_model,
                ShadowCompareRecord.shadow_model,
                func.count(ShadowCompareRecord.id),
                func.avg(ShadowCompareRecord.primary_ms),
                func.avg(ShadowCompareRecord.shadow_ms),
                func.sum(ShadowCompareRecord.primary_cost_cny),
                func.sum(ShadowCompareRecord.shadow_cost_cny),
                func.avg(ShadowCompareRecord.primary_score),
                func.avg(ShadowCompareRecord.shadow_score),
            )
            .group_by(ShadowCompareRecord.primary_model, ShadowCompareRecord.shadow_model)
            .order_by(desc(func.count(ShadowCompareRecord.id)))
        )
    ).all()
    summary = []
    for r in agg_rows:
        p_cost = float(r[5] or 0.0)
        s_cost = float(r[6] or 0.0)
        savings_pct = round(((p_cost - s_cost) / p_cost) * 100.0, 1) if p_cost > 1e-9 else 0.0
        summary.append(
            {
                "primary_model": r[0],
                "shadow_model": r[1],
                "sample_count": int(r[2] or 0),
                "avg_primary_ms": round(float(r[3] or 0.0), 1),
                "avg_shadow_ms": round(float(r[4] or 0.0), 1),
                "total_primary_cost_cny": round(p_cost, 6),
                "total_shadow_cost_cny": round(s_cost, 6),
                "cost_savings_pct": savings_pct,
                "avg_primary_score": round(float(r[7] or 0.0), 2),
                "avg_shadow_score": round(float(r[8] or 0.0), 2),
            }
        )

    shadow_details = await log_storage.load_detail_docs(
        "shadow_compare_details",
        [r.primary_request_id for r in rows if getattr(r, "detail_ref", "")],
    )
    items = []
    for r in rows:
        ext = shadow_details.get(r.primary_request_id) or {}
        items.append(
            {
                "id": r.id,
                "primary_request_id": r.primary_request_id,
                "primary_model": r.primary_model,
                "shadow_model": r.shadow_model,
                "primary_ms": r.primary_ms,
                "shadow_ms": r.shadow_ms,
                "primary_cost_cny": round(r.primary_cost_cny, 6),
                "shadow_cost_cny": round(r.shadow_cost_cny, 6),
                "primary_tokens": r.primary_tokens,
                "shadow_tokens": r.shadow_tokens,
                "primary_score": r.primary_score,
                "shadow_score": r.shadow_score,
                "shadow_status": r.shadow_status,
                "prompt_preview": str(ext.get("prompt_preview") or r.prompt_preview or ""),
                "primary_preview": str(ext.get("primary_preview") or r.primary_preview or ""),
                "shadow_preview": str(ext.get("shadow_preview") or r.shadow_preview or ""),
                "detail_ref": getattr(r, "detail_ref", "") or "",
                "created_at": r.created_at.isoformat() if r.created_at else None,
            }
        )
    return {"items": items, "by_pair": summary, "config": shadow_cfg}


@governance_v2_router.put("/shadow-compares/config")
async def update_shadow_config(
    body: ShadowConfigUpdate,
    request: Request,
    principal: AuthPrincipal = Depends(require_perm("plugins:write")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    _require_global_scope(principal, "修改全局影子流量配置")
    row = await db.get(PluginConfig, "router_fallback")
    if row is None:
        raise HTTPException(status_code=404, detail="router_fallback 插件未初始化")
    cfg = json.loads(row.config_json or "{}")
    cfg["shadow_enabled"] = body.enabled
    cfg["shadow_source_model"] = body.source_model.strip()
    cfg["shadow_target_model"] = body.target_model.strip()
    cfg["shadow_sample_rate"] = body.sample_rate
    row.config_json = json.dumps(cfg, ensure_ascii=False)
    await db.commit()
    await plugin_manager.sync_from_db(db)
    await cluster_manager.broadcast_reload("plugins")
    await _audit(db, principal, action="shadow.update", resource_type="plugin", resource_name="router_fallback", detail=body.model_dump(), request=request)
    return {"config": body.model_dump()}


# ---------------------------------------------------------------------------
# #6 End-User Quotas & Multi-Dimensional Cost Tags Allocation
# ---------------------------------------------------------------------------


class EndUserQuotaCreate(BaseModel):
    user_id: str = Field(..., min_length=1, max_length=120)
    display_name: str = ""
    department: str = ""
    daily_budget_cny: float = Field(default=0.0, ge=0.0, le=100_000_000, allow_inf_nan=False)
    monthly_budget_cny: float = Field(default=0.0, ge=0.0, le=100_000_000, allow_inf_nan=False)
    rpm_limit: int = Field(default=0, ge=0)
    enabled: bool = True


class EndUserQuotaUpdate(BaseModel):
    display_name: str | None = None
    department: str | None = None
    daily_budget_cny: float | None = Field(default=None, ge=0.0, le=100_000_000, allow_inf_nan=False)
    monthly_budget_cny: float | None = Field(default=None, ge=0.0, le=100_000_000, allow_inf_nan=False)
    used_daily_cny: float | None = Field(default=None, ge=0.0, le=100_000_000, allow_inf_nan=False)
    used_monthly_cny: float | None = Field(default=None, ge=0.0, le=100_000_000, allow_inf_nan=False)
    rpm_limit: int | None = Field(default=None, ge=0)
    enabled: bool | None = None


def _serialize_end_user(rec: EndUserQuota) -> dict[str, Any]:
    return {
        "id": rec.id,
        "user_id": rec.user_id,
        "display_name": rec.display_name or rec.user_id,
        "department": rec.department,
        "daily_budget_cny": rec.daily_budget_cny,
        "monthly_budget_cny": rec.monthly_budget_cny,
        "used_daily_cny": round(rec.used_daily_cny, 6),
        "used_monthly_cny": round(rec.used_monthly_cny, 6),
        "rpm_limit": rec.rpm_limit,
        "enabled": rec.enabled,
        "created_at": rec.created_at.isoformat() if rec.created_at else None,
    }


@governance_v2_router.get("/end-user-quotas")
async def list_end_user_quotas(
    principal: AuthPrincipal = Depends(require_perm("apps:read")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    _require_global_scope(principal, "查看终端用户配额列表")
    rows = (await db.execute(select(EndUserQuota).order_by(EndUserQuota.id))).scalars().all()
    changed = False
    for r in rows:
        if await atomic_reset_end_user_quota(db, r):
            changed = True
    if changed:
        await db.commit()
    return {"items": [_serialize_end_user(r) for r in rows]}


@governance_v2_router.post("/end-user-quotas")
async def create_end_user_quota(
    body: EndUserQuotaCreate,
    request: Request,
    principal: AuthPrincipal = Depends(require_perm("apps:write")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    _require_global_scope(principal, "终端用户配额管理")
    uid = body.user_id.strip()
    if not uid:
        raise HTTPException(status_code=400, detail="终端用户 ID 不能为空")
    exists = (await db.execute(select(EndUserQuota).where(EndUserQuota.user_id == uid))).scalar_one_or_none()
    if exists is not None:
        raise HTTPException(status_code=409, detail=f"终端用户「{uid}」的限额配置已存在")
    now = datetime.now(timezone.utc)
    rec = EndUserQuota(
        user_id=uid,
        display_name=(body.display_name or uid).strip(),
        department=body.department.strip(),
        daily_budget_cny=body.daily_budget_cny,
        monthly_budget_cny=body.monthly_budget_cny,
        rpm_limit=body.rpm_limit,
        daily_reset_at=now,
        monthly_reset_at=now,
        enabled=body.enabled,
    )
    db.add(rec)
    try:
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise HTTPException(status_code=409, detail=f"终端用户「{uid}」的限额配置已存在") from exc
    await db.refresh(rec)
    await _audit(db, principal, action="end_user_quota.create", resource_type="end_user_quota", resource_name=uid, detail=body.model_dump(), request=request)
    return {"item": _serialize_end_user(rec)}


@governance_v2_router.patch("/end-user-quotas/{quota_id}")
async def update_end_user_quota(
    quota_id: int,
    body: EndUserQuotaUpdate,
    request: Request,
    principal: AuthPrincipal = Depends(require_perm("apps:write")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    _require_global_scope(principal, "修改终端用户配额")
    rec = await db.get(EndUserQuota, quota_id)
    if rec is None:
        raise HTTPException(status_code=404, detail="终端用户限额不存在")
    if body.display_name is not None:
        rec.display_name = body.display_name.strip()
    if body.department is not None:
        rec.department = body.department.strip()
    if body.daily_budget_cny is not None:
        rec.daily_budget_cny = max(0.0, body.daily_budget_cny)
    if body.monthly_budget_cny is not None:
        rec.monthly_budget_cny = max(0.0, body.monthly_budget_cny)
    if body.used_daily_cny is not None:
        rec.used_daily_cny = max(0.0, body.used_daily_cny)
    if body.used_monthly_cny is not None:
        rec.used_monthly_cny = max(0.0, body.used_monthly_cny)
    if body.rpm_limit is not None:
        rec.rpm_limit = max(0, body.rpm_limit)
    if body.enabled is not None:
        rec.enabled = body.enabled
    await db.commit()
    await db.refresh(rec)
    await _audit(db, principal, action="end_user_quota.update", resource_type="end_user_quota", resource_name=rec.user_id, request=request)
    return {"item": _serialize_end_user(rec)}


@governance_v2_router.delete("/end-user-quotas/{quota_id}")
async def delete_end_user_quota(
    quota_id: int,
    request: Request,
    principal: AuthPrincipal = Depends(require_perm("apps:write")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    _require_global_scope(principal, "删除终端用户配额")
    rec = await db.get(EndUserQuota, quota_id)
    if rec is None:
        raise HTTPException(status_code=404, detail="终端用户限额不存在")
    uid = rec.user_id
    await db.delete(rec)
    await db.commit()
    await _audit(db, principal, action="end_user_quota.delete", resource_type="end_user_quota", resource_name=uid, request=request)
    return {"ok": True}


@governance_v2_router.get("/finops/cost-tags")
async def get_cost_allocation_by_tags(
    days: int = Query(default=30, ge=1, le=365),
    principal: AuthPrincipal = Depends(require_perm("overview:read")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    from datetime import timedelta

    allowed_keys = await _visible_key_filters_v2(db, principal)
    if allowed_keys is not None and not allowed_keys:
        return {"days": days, "by_tag": [], "by_user": []}

    from sqlalchemy import or_

    since = datetime.now(timezone.utc) - timedelta(days=days)
    base_where = [
        AuditLog.created_at >= since,
        or_(AuditLog.status_code == 200, AuditLog.cost_cny > 0, AuditLog.free_tokens_consumed > 0),
    ]
    if allowed_keys is not None:
        base_where.append(AuditLog.key_value.in_(allowed_keys))

    # SQL-aggregate by_user directly to avoid loading all rows for up to 365 days into Python RAM
    user_rows = (
        await db.execute(
            select(
                AuditLog.caller_user,
                func.count(AuditLog.id),
                func.coalesce(func.sum(AuditLog.prompt_tokens + AuditLog.completion_tokens), 0),
                func.coalesce(func.sum(AuditLog.cost_cny), 0.0),
            )
            .where(*base_where, AuditLog.caller_user.is_not(None), AuditLog.caller_user != "")
            .group_by(AuditLog.caller_user)
            .order_by(desc(func.coalesce(func.sum(AuditLog.cost_cny), 0.0)), desc(func.count(AuditLog.id)))
            .limit(200)
        )
    ).all()
    user_list = [
        {
            "user_id": str(r[0]).strip(),
            "requests": int(r[1] or 0),
            "tokens": int(r[2] or 0),
            "cost_cny": round(float(r[3] or 0.0), 6),
        }
        for r in user_rows
        if str(r[0] or "").strip()
    ]

    # SQL-aggregate identical cost_tags strings first, then split comma-delimited tags in Python
    tag_groups = (
        await db.execute(
            select(
                AuditLog.cost_tags,
                func.count(AuditLog.id),
                func.coalesce(func.sum(AuditLog.prompt_tokens + AuditLog.completion_tokens), 0),
                func.coalesce(func.sum(AuditLog.cost_cny), 0.0),
            )
            .where(*base_where, AuditLog.cost_tags.is_not(None), AuditLog.cost_tags != "")
            .group_by(AuditLog.cost_tags)
            .limit(2000)
        )
    ).all()
    by_tag: dict[str, dict[str, Any]] = {}
    for raw_tags, cnt, toks, cost in tag_groups:
        c_val = float(cost or 0.0)
        t_val = int(toks or 0)
        n_val = int(cnt or 0)
        for tag in {t.strip() for t in str(raw_tags or "").split(",") if t.strip()}:
            tb = by_tag.setdefault(tag, {"tag": tag, "requests": 0, "tokens": 0, "cost_cny": 0.0})
            tb["requests"] += n_val
            tb["tokens"] += t_val
            tb["cost_cny"] += c_val

    tag_list = sorted(by_tag.values(), key=lambda x: (x["cost_cny"], x["requests"]), reverse=True)
    for it in tag_list:
        it["cost_cny"] = round(it["cost_cny"], 6)
    return {"days": days, "by_tag": tag_list, "by_user": user_list}


# ---------------------------------------------------------------------------
# #7 Provider Invoice Reconciliation
# ---------------------------------------------------------------------------


class InvoicePreviewBody(BaseModel):
    provider_name: str = Field(..., min_length=1)
    period_start: str
    period_end: str
    official_cost_cny: float = Field(..., ge=0.0, le=100_000_000, allow_inf_nan=False)
    note: str = ""


@governance_v2_router.post("/finops/reconciliations/preview")
async def preview_reconciliation(
    body: InvoicePreviewBody,
    principal: AuthPrincipal = Depends(require_perm("overview:read")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    _require_global_scope(principal, "供应商账单核对预览")
    prov = body.provider_name.strip()
    if not prov:
        raise HTTPException(status_code=400, detail="供应商名称不能为空")
    try:
        res = await preview_provider_reconciliation(
            db,
            provider_name=prov,
            period_start=body.period_start,
            period_end=body.period_end,
            official_cost_cny=body.official_cost_cny,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=f"日期格式错误（应为 YYYY-MM-DD）：{exc}") from exc
    return {"preview": res}


@governance_v2_router.get("/finops/reconciliations")
async def list_reconciliations(
    principal: AuthPrincipal = Depends(require_perm("overview:read")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    _require_global_scope(principal, "查看供应商账单核对记录")
    rows = (
        await db.execute(select(ProviderInvoiceRecord).order_by(desc(ProviderInvoiceRecord.created_at), desc(ProviderInvoiceRecord.id)).limit(100))
    ).scalars().all()
    return {"items": [serialize_invoice(r) for r in rows]}


@governance_v2_router.post("/finops/reconciliations")
async def create_reconciliation(
    body: InvoicePreviewBody,
    request: Request,
    principal: AuthPrincipal = Depends(require_perm("apps:write")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    _require_global_scope(principal, "供应商账单核对记录保存")
    prov = body.provider_name.strip()
    if not prov:
        raise HTTPException(status_code=400, detail="供应商名称不能为空")
    try:
        res = await preview_provider_reconciliation(
            db,
            provider_name=prov,
            period_start=body.period_start,
            period_end=body.period_end,
            official_cost_cny=body.official_cost_cny,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=f"日期格式错误（应为 YYYY-MM-DD）：{exc}") from exc

    rec = ProviderInvoiceRecord(
        provider_name=res["provider_name"],
        period_start=res["period_start"],
        period_end=res["period_end"],
        official_cost_cny=res["official_cost_cny"],
        gateway_cost_cny=res["gateway_cost_cny"],
        diff_cny=res["diff_cny"],
        diff_pct=res["diff_pct"],
        gateway_requests=res["gateway_requests"],
        gateway_tokens=res["gateway_tokens"],
        diagnosis=res["diagnosis"][:512],
        note=body.note.strip()[:255],
        created_by=principal.username,
    )
    db.add(rec)
    await db.commit()
    await db.refresh(rec)
    await _audit(db, principal, action="reconciliation.create", resource_type="invoice", resource_name=rec.provider_name, detail={"diff_pct": rec.diff_pct}, request=request)
    return {"item": serialize_invoice(rec), "by_model": res["by_model"]}


@governance_v2_router.delete("/finops/reconciliations/{rec_id}")
async def delete_reconciliation(
    rec_id: int,
    request: Request,
    principal: AuthPrincipal = Depends(require_perm("apps:write")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    _require_global_scope(principal, "删除供应商账单核对记录")
    rec = await db.get(ProviderInvoiceRecord, rec_id)
    if rec is None:
        raise HTTPException(status_code=404, detail="对账记录不存在")
    await db.delete(rec)
    await db.commit()
    await _audit(db, principal, action="reconciliation.delete", resource_type="invoice", resource_name=str(rec_id), request=request)
    return {"ok": True}


# ---------------------------------------------------------------------------
# #8 Audit Log Full Replay Payload & Capture Settings
# ---------------------------------------------------------------------------


class ReplayCaptureUpdate(BaseModel):
    enabled: bool = True
    max_bytes: int = Field(default=16384, ge=1024, le=65536)
    mask_pii: bool = True


@governance_v2_router.get("/settings/replay-capture")
async def get_replay_capture_settings(
    _: AuthPrincipal = Depends(require_perm("logs:read")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    await replay_capture.sync_from_db(db)
    return {"config": replay_capture.get_config()}


@governance_v2_router.put("/settings/replay-capture")
async def update_replay_capture_settings(
    body: ReplayCaptureUpdate,
    request: Request,
    principal: AuthPrincipal = Depends(require_perm("plugins:write")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    _require_global_scope(principal, "修改全局日志重放脱敏配置")
    saved = await replay_capture.save_config(db, body.model_dump())
    from app.core.cluster import cluster_manager

    await cluster_manager.broadcast_reload("replay")
    await _audit(db, principal, action="replay_capture.update", resource_type="system_setting", resource_name="replay_capture_config", detail=saved, request=request)
    return {"config": saved}


@governance_v2_router.get("/logs/{log_id}/replay-payload")
async def get_log_replay_payload(
    log_id: int,
    principal: AuthPrincipal = Depends(require_perm("logs:read")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    row = await db.get(AuditLog, log_id)
    if row is None:
        raise HTTPException(status_code=404, detail="审计日志不存在")
    allowed_keys = await _visible_key_filters_v2(db, principal)
    if allowed_keys is not None and row.key_value not in allowed_keys:
        raise HTTPException(status_code=403, detail="权限不足：当前数据范围无权查看该请求的回放负载")
    loaded = await log_storage.load_audit_payload(row)
    response_capture = loaded.get("response_capture") if isinstance(loaded, dict) else None
    recorded_billing = loaded.get("billing_breakdown") if isinstance(loaded, dict) else None
    if not isinstance(recorded_billing, dict):
        tags_list = [t.strip() for t in (row.tags or "").split(",") if t.strip()]
        inferred_mode = next(
            (t.split(":", 1)[1] for t in tags_list if t.startswith("billing:") and ":" in t),
            "realtime_ws" if "realtime_ws" in tags_list else ("cache_hit" if "cache_hit" in tags_list else "token"),
        )
        traces = (await log_storage.load_audit_traces([row])).get(row.request_id, [])
        billing_detail = next(
            (
                str(t.get("detail") or "")
                for t in reversed(traces)
                if isinstance(t, dict) and t.get("plugin") in {"billing_audit", "realtime_ws"}
            ),
            "",
        )
        recorded_billing = {
            "source": "synthesized",
            "billing_mode": inferred_mode,
            "plugin_name": "realtime_ws" if inferred_mode == "realtime_ws" else "",
            "matched_tier": "",
            "formula_used": "",
            "extracted_metrics": {
                "prompt_tokens": int(row.prompt_tokens or 0),
                "completion_tokens": int(row.completion_tokens or 0),
                "cached_tokens": int(getattr(row, "cached_tokens", 0) or 0),
                "cache_write_tokens": int(getattr(row, "cache_write_tokens", 0) or 0),
            },
            "extracted_sources": {},
            "base_cost_cny": round(float(row.cost_cny or 0.0), 6),
            "applied_discount": 1.0,
            "in_off_peak": False,
            "free_tokens_consumed": int(getattr(row, "free_tokens_consumed", 0) or 0),
            "cost_cny": round(float(row.cost_cny or 0.0), 6),
            "summary": billing_detail or f"¥{float(row.cost_cny or 0.0):.6f}",
        }

    _internal_envelope_keys = {"response_capture", "billing_breakdown"}
    if isinstance(loaded, dict) and loaded.get("messages"):
        clean_payload = {k: v for k, v in loaded.items() if k not in _internal_envelope_keys}
        return {
            "full_captured": True,
            "payload": clean_payload,
            "payload_uri": getattr(row, "payload_uri", "") or "",
            "response_capture": response_capture,
            "billing_breakdown": recorded_billing,
        }
    return {
        "full_captured": False,
        "payload": {
            "model": row.logical_model,
            "messages": [{"role": "user", "content": row.prompt_preview or ""}],
            "temperature": None,
            "max_tokens": None,
        },
        "payload_uri": getattr(row, "payload_uri", "") or "",
        "response_capture": response_capture,
        "billing_breakdown": recorded_billing,
    }


# ---------------------------------------------------------------------------
# #9 Offline Batch Jobs (/api/batches & OpenAI-compatible /v1/batches)
# ---------------------------------------------------------------------------


class BatchJobCreateBody(BaseModel):
    name: str = ""
    app_id: int
    model_name: str
    off_peak_only: bool = False
    concurrency: int = Field(default=2, ge=1, le=8)
    items: list[dict[str, Any]] = Field(..., min_length=1, max_length=200)
    run_immediately: bool = True


class PublicBatchCreateBody(BaseModel):
    name: str = ""
    model: str
    off_peak_only: bool = False
    concurrency: int = Field(default=2, ge=1, le=8)
    items: list[dict[str, Any]] = Field(..., min_length=1, max_length=200)


async def _require_batch_access(db: AsyncSession, principal: AuthPrincipal, job: BatchJob) -> None:
    if principal.is_super_admin or principal.data_scope == "all":
        return
    vk = await db.get(VirtualKey, job.app_id)
    if vk is None or not principal.can_access_app(vk):
        raise HTTPException(status_code=403, detail="权限不足：当前数据范围无权操作该批量任务")


@governance_v2_router.get("/batches")
async def list_batch_jobs(
    principal: AuthPrincipal = Depends(require_perm("apps:read")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    visible_apps = await _visible_app_ids_v2(db, principal)
    if visible_apps is not None and not visible_apps:
        return {"items": []}
    stmt = select(BatchJob).order_by(desc(BatchJob.created_at), desc(BatchJob.id)).limit(100)
    if visible_apps is not None:
        stmt = stmt.where(BatchJob.app_id.in_(visible_apps))
    rows = (await db.execute(stmt)).scalars().all()
    return {"items": [serialize_batch_job(r) for r in rows]}


@governance_v2_router.post("/batches")
async def create_batch_job(
    body: BatchJobCreateBody,
    request: Request,
    principal: AuthPrincipal = Depends(require_perm("apps:write")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    vk = await db.get(VirtualKey, body.app_id)
    if vk is None or not vk.active:
        raise HTTPException(status_code=404, detail="目标应用不存在或已停用")
    if not principal.can_access_app(vk):
        raise HTTPException(status_code=403, detail="无权为该应用创建批量任务")
    if vk.expires_at is not None:
        exp = vk.expires_at if vk.expires_at.tzinfo else vk.expires_at.replace(tzinfo=timezone.utc)
        if exp <= datetime.now(timezone.utc):
            raise HTTPException(status_code=403, detail=f"应用「{vk.name}」的 App Key 已过期")
    client_ip = extract_client_ip(request)
    if (
        (vk.ip_whitelist or "").strip()
        and not (principal.is_super_admin or principal.data_scope == "all")
        and not _is_ip_allowed(client_ip, vk.ip_whitelist)
    ):
        raise HTTPException(status_code=403, detail=f"来源 IP ({client_ip or 'unknown'}) 不在应用白名单内")
    clean_model = body.model_name.strip()
    if not clean_model:
        raise HTTPException(status_code=400, detail="目标模型名称不能为空")
    serialized_items = json.dumps(body.items, ensure_ascii=False)
    if len(serialized_items.encode("utf-8")) > 2 * 1024 * 1024:
        raise HTTPException(status_code=413, detail="批量输入总大小超出 2MB 上限")
    active_cnt = int(
        (
            await db.scalar(
                select(func.count(BatchJob.id)).where(
                    BatchJob.app_id == vk.id,
                    BatchJob.status.in_(["queued", "running", "paused_peak"]),
                )
            )
        )
        or 0
    )
    if active_cnt >= 20:
        raise HTTPException(status_code=429, detail="该应用在途批量任务数已达上限（20），请等待现有任务完成后再提交")
    bid = f"batch_{uuid.uuid4().hex[:12]}"
    blob_in = await log_storage.write_batch_input(bid, body.items)
    job = BatchJob(
        batch_id=bid,
        name=(body.name or f"批量任务 {clean_model}").strip()[:120],
        app_id=vk.id,
        app_name=vk.name,
        model_name=clean_model,
        status="queued",
        off_peak_only=body.off_peak_only,
        concurrency=body.concurrency,
        total_items=len(body.items),
        input_items_json=blob_in.inline_json,
        input_uri=blob_in.uri,
        created_by=principal.username,
    )
    db.add(job)
    await db.commit()
    await db.refresh(job)
    await _audit(
        db,
        principal,
        action="batch.create",
        resource_type="batch",
        resource_name=bid,
        detail={"app_id": vk.id, "model": job.model_name, "items": job.total_items},
        request=request,
    )
    if body.run_immediately:
        batch_runner.schedule(bid)
    return {"item": serialize_batch_job(job)}


@governance_v2_router.get("/batches/{batch_id}")
async def get_batch_job(
    batch_id: str,
    principal: AuthPrincipal = Depends(require_perm("apps:read")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    job = (await db.execute(select(BatchJob).where(BatchJob.batch_id == batch_id))).scalar_one_or_none()
    if job is None:
        raise HTTPException(status_code=404, detail="批量任务不存在")
    await _require_batch_access(db, principal, job)
    return {"item": await serialize_batch_job_async(job, include_results=True)}


@governance_v2_router.post("/batches/{batch_id}/run-now")
async def run_batch_job_now(
    batch_id: str,
    request: Request,
    principal: AuthPrincipal = Depends(require_perm("apps:write")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    job = (await db.execute(select(BatchJob).where(BatchJob.batch_id == batch_id))).scalar_one_or_none()
    if job is None:
        raise HTTPException(status_code=404, detail="批量任务不存在")
    await _require_batch_access(db, principal, job)
    if job.status in {"completed", "failed", "cancelled"}:
        raise HTTPException(status_code=409, detail=f"该批量任务已处于终态 ({job.status})，不可重复执行")
    if job.status == "running" or batch_runner.is_running(batch_id):
        raise HTTPException(status_code=409, detail="该批量任务正在执行中，请勿重复触发")
    res = await batch_runner.run_job(batch_id)
    # B18: Re-query instead of db.refresh(job) so concurrent DELETE never throws InvalidRequestError 500
    db.expire_all()
    latest = (await db.execute(select(BatchJob).where(BatchJob.batch_id == batch_id))).scalar_one_or_none()
    await _audit(db, principal, action="batch.run", resource_type="batch", resource_name=batch_id, request=request)
    if latest is None:
        return {"ok": True, "run_result": res, "item": None}
    return {"ok": True, "run_result": res, "item": await serialize_batch_job_async(latest, include_results=True)}


@governance_v2_router.post("/batches/{batch_id}/cancel")
async def cancel_batch_job(
    batch_id: str,
    request: Request,
    principal: AuthPrincipal = Depends(require_perm("apps:write")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    job = (await db.execute(select(BatchJob).where(BatchJob.batch_id == batch_id))).scalar_one_or_none()
    if job is None:
        raise HTTPException(status_code=404, detail="批量任务不存在")
    await _require_batch_access(db, principal, job)
    if job.status in {"completed", "failed", "cancelled"}:
        raise HTTPException(status_code=409, detail=f"批量任务已处于终态 ({job.status})，无需取消")
    if batch_runner.is_running(batch_id):
        batch_runner.mark_cancelled(batch_id)
    from app.core.cluster import cluster_manager

    await cluster_manager.broadcast_reload("batch_cancel", {"batch_id": batch_id})
    if job.status in {"queued", "paused_peak", "running"}:
        job.status = "cancelled"
        job.finished_at = datetime.now(timezone.utc)
        await db.commit()
    await _audit(db, principal, action="batch.cancel", resource_type="batch", resource_name=batch_id, request=request)
    return {"ok": True, "item": serialize_batch_job(job)}


@governance_v2_router.get("/batches/{batch_id}/results")
async def download_batch_results_jsonl(
    batch_id: str,
    principal: AuthPrincipal = Depends(require_perm("apps:read")),
    db: AsyncSession = Depends(get_db),
) -> PlainTextResponse:
    job = (await db.execute(select(BatchJob).where(BatchJob.batch_id == batch_id))).scalar_one_or_none()
    if job is None:
        raise HTTPException(status_code=404, detail="批量任务不存在")
    await _require_batch_access(db, principal, job)
    rows = await log_storage.load_batch_results(job)
    jsonl = "\n".join(json.dumps(r, ensure_ascii=False) for r in rows)
    return PlainTextResponse(
        content=jsonl,
        media_type="application/x-ndjson; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{batch_id}_results.jsonl"'},
    )


@governance_v2_router.delete("/batches/{batch_id}")
async def delete_batch_job(
    batch_id: str,
    request: Request,
    principal: AuthPrincipal = Depends(require_perm("apps:write")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    job = (await db.execute(select(BatchJob).where(BatchJob.batch_id == batch_id))).scalar_one_or_none()
    if job is None:
        raise HTTPException(status_code=404, detail="批量任务不存在")
    await _require_batch_access(db, principal, job)
    if batch_runner.is_running(batch_id):
        batch_runner.mark_cancelled(batch_id)
    from app.core.cluster import cluster_manager

    await cluster_manager.broadcast_reload("batch_cancel", {"batch_id": batch_id})
    await log_storage.delete_batch_blobs(job)
    await db.delete(job)
    await db.commit()
    await _audit(db, principal, action="batch.delete", resource_type="batch", resource_name=batch_id, request=request)
    return {"ok": True}


async def _auth_batch_app_key(authorization: str | None, request: Request, db: AsyncSession) -> VirtualKey:
    if not authorization or not authorization.lower().startswith("bearer "):
        raise HTTPException(status_code=401, detail="缺少有效 App Key")
    raw = authorization[7:].strip()
    if not raw or raw.startswith("sha256:"):
        raise HTTPException(status_code=401, detail="无效的 App Key 格式")
    h = hash_app_key(raw)
    vk = (
        await db.execute(
            select(VirtualKey).where(
                or_(
                    VirtualKey.key_hash == h,
                    VirtualKey.secondary_key_hash == h,
                    VirtualKey.key_value == raw,
                    VirtualKey.key_value == f"sha256:{h}",
                )
            )
        )
    ).scalar_one_or_none()
    if vk is None or not vk.active:
        raise HTTPException(status_code=401, detail="无效或已停用的 App Key")
    is_primary_b = (vk.key_hash and vk.key_hash == h) or vk.key_value == raw or vk.key_value == f"sha256:{h}"
    if not is_primary_b and getattr(vk, "secondary_key_hash", "") == h:
        sec_exp = getattr(vk, "secondary_key_expires_at", None)
        if sec_exp is None:
            raise HTTPException(status_code=401, detail="旧 App Key 已失效，请切换至新 Key")
        sec_exp_utc = sec_exp if sec_exp.tzinfo else sec_exp.replace(tzinfo=timezone.utc)
        if sec_exp_utc <= datetime.now(timezone.utc):
            raise HTTPException(status_code=401, detail="旧 App Key 宽限期已过，请切换至新 Key")
    if vk.expires_at is not None:
        exp = vk.expires_at if vk.expires_at.tzinfo else vk.expires_at.replace(tzinfo=timezone.utc)
        if exp <= datetime.now(timezone.utc):
            raise HTTPException(status_code=401, detail=f"应用「{vk.name}」的 App Key 已过期")
    client_ip = extract_client_ip(request)
    if (vk.ip_whitelist or "").strip() and not _is_ip_allowed(client_ip, vk.ip_whitelist):
        raise HTTPException(status_code=403, detail=f"来源 IP ({client_ip or 'unknown'}) 不在应用白名单内")
    return vk


@batches_public_router.post("/batches")
async def public_create_batch(
    body: PublicBatchCreateBody,
    request: Request,
    authorization: str | None = Header(default=None),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    vk = await _auth_batch_app_key(authorization, request, db)
    clean_model = body.model.strip()
    if not clean_model:
        raise HTTPException(status_code=400, detail="model 名称不能为空")
    serialized_items = json.dumps(body.items, ensure_ascii=False)
    if len(serialized_items.encode("utf-8")) > 2 * 1024 * 1024:
        raise HTTPException(status_code=413, detail="批量输入总大小超出 2MB 上限")
    active_cnt = int(
        (
            await db.scalar(
                select(func.count(BatchJob.id)).where(
                    BatchJob.app_id == vk.id,
                    BatchJob.status.in_(["queued", "running", "paused_peak"]),
                )
            )
        )
        or 0
    )
    if active_cnt >= 20:
        raise HTTPException(status_code=429, detail="该应用在途批量任务数已达上限（20），请等待现有任务完成后再提交")
    bid = f"batch_{uuid.uuid4().hex[:12]}"
    blob_in = await log_storage.write_batch_input(bid, body.items)
    job = BatchJob(
        batch_id=bid,
        name=(body.name or f"API Batch {clean_model}").strip()[:120],
        app_id=vk.id,
        app_name=vk.name,
        model_name=clean_model,
        status="queued",
        off_peak_only=body.off_peak_only,
        concurrency=body.concurrency,
        total_items=len(body.items),
        input_items_json=blob_in.inline_json,
        input_uri=blob_in.uri,
        created_by=vk.name,
    )
    db.add(job)
    await db.commit()
    await db.refresh(job)
    batch_runner.schedule(bid)
    return {**serialize_batch_job(job), "id": bid, "object": "batch"}


@batches_public_router.get("/batches/{batch_id}")
async def public_get_batch(
    batch_id: str,
    request: Request,
    authorization: str | None = Header(default=None),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    vk = await _auth_batch_app_key(authorization, request, db)
    job = (await db.execute(select(BatchJob).where(BatchJob.batch_id == batch_id, BatchJob.app_id == vk.id))).scalar_one_or_none()
    if job is None:
        raise HTTPException(status_code=404, detail="Batch 不存在或无权查看")
    return {**(await serialize_batch_job_async(job, include_results=True)), "id": job.batch_id, "object": "batch"}


# ---------------------------------------------------------------------------
# #10 Config Version Snapshots, Diff & One-Click Rollback
# ---------------------------------------------------------------------------


class SnapshotCreateBody(BaseModel):
    change_summary: str = Field(default="手动保存配置快照", max_length=255)


@governance_v2_router.get("/config/snapshots")
async def list_config_snapshots(
    principal: AuthPrincipal = Depends(require_perm("plugins:read")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    _require_global_scope(principal, "查看全平台配置快照")
    rows = (await db.execute(select(ConfigSnapshot).order_by(desc(ConfigSnapshot.id)).limit(30))).scalars().all()
    return {"items": [serialize_snapshot(r) for r in rows]}


@governance_v2_router.post("/config/snapshots")
async def manual_create_config_snapshot(
    body: SnapshotCreateBody,
    principal: AuthPrincipal = Depends(require_perm("plugins:write")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    _require_global_scope(principal, "创建全平台配置快照")
    snap = await create_config_snapshot(db, actor_username=principal.username, change_summary=body.change_summary)
    return {"item": serialize_snapshot(snap)}


@governance_v2_router.get("/config/snapshots/{snap_id}/diff")
async def diff_config_snapshot(
    snap_id: int,
    principal: AuthPrincipal = Depends(require_perm("plugins:read")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    _require_global_scope(principal, "查看配置快照差异")
    if not principal.is_super_admin and not principal.has_perm("prompts:read"):
        raise HTTPException(status_code=403, detail="权限不足：查看快照差异需要 prompts:read 权限")
    snap = await db.get(ConfigSnapshot, snap_id)
    if snap is None:
        raise HTTPException(status_code=404, detail="配置快照不存在")
    live = await export_live_bundle(db)
    try:
        target = json.loads(snap.bundle_json or "{}")
    except json.JSONDecodeError as exc:
        raise HTTPException(status_code=500, detail="配置快照 JSON 已损坏") from exc
    diff = compute_bundle_diff(target if isinstance(target, dict) else {}, live)
    return {"snapshot": serialize_snapshot(snap), "diff": diff}


@governance_v2_router.post("/config/snapshots/{snap_id}/rollback")
async def rollback_config_snapshot(
    snap_id: int,
    request: Request,
    principal: AuthPrincipal = Depends(require_perm("plugins:write")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    _require_global_scope(principal, "回滚全平台配置快照")
    if not principal.is_super_admin and not principal.has_perm("prompts:write"):
        raise HTTPException(status_code=403, detail="权限不足：回滚配置快照会覆盖 Prompt 模板，需要 prompts:write 权限")
    if not principal.is_super_admin and not principal.has_perm("models:write"):
        raise HTTPException(status_code=403, detail="权限不足：回滚配置快照会覆盖路由规则，需要 models:write 权限")
    snap = await db.get(ConfigSnapshot, snap_id)
    if snap is None:
        raise HTTPException(status_code=404, detail="配置快照不存在")
    try:
        res = await rollback_to_snapshot(
            db,
            snap,
            actor_username=principal.username,
            allow_disable_core_plugins=principal.is_super_admin,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    await _audit(db, principal, action="config.rollback", resource_type="config_snapshot", resource_name=snap.version_tag, detail=res, request=request)
    return res
