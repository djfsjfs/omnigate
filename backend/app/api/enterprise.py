from __future__ import annotations

from datetime import datetime, timezone
import json
import re
import secrets
import time
import uuid
from typing import Any

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request
from fastapi.responses import JSONResponse, RedirectResponse, Response
import httpx
from pydantic import BaseModel, Field
from sqlalchemy import desc, func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config_snapshots import create_config_snapshot
from app.core.finops_reports import (
    build_department_finops_summary,
    maybe_reset_department_budget,
    send_department_finops_report,
)
from app.core.http_client import get_http_client
from app.core.otel_exporter import otel_exporter
from app.core.quality_judge import quality_judge
from app.core.security import (
    AuthPrincipal,
    create_admin_token,
    decrypt_secret,
    encrypt_secret,
    extract_client_ip,
    get_current_principal,
    hash_app_key,
    hash_password,
    record_admin_audit,
    require_admin_auth,
    require_perm,
    require_super_admin,
    resolve_principal_from_username,
    validate_upstream_base_url,
    validate_upstream_base_url_async,
)
from app.core.sso import (
    SSO_PRESETS,
    build_sso_authorize_url,
    consume_sso_state,
    exchange_sso_code_for_user,
    issue_sso_state,
    load_sso_config,
    save_sso_config,
)
from app.db.database import get_db
from app.db.models import (
    AdminUser,
    AppModelGrant,
    AuditLog,
    DepartmentBudget,
    InAppNotification,
    McpServer,
    QualityEvalRecord,
    Role,
    RoutingRule,
    VirtualKey,
    ApprovalRequest,
)
from app.plugins import cost_anomaly_guard_plugin
from app.plugins.auth_quota import _atomic_reset_periodic_budget, _is_ip_allowed

enterprise_public_router = APIRouter(prefix="/api/auth/sso", tags=["sso"])
enterprise_router = APIRouter(
    prefix="/api",
    tags=["enterprise"],
    dependencies=[Depends(require_admin_auth)],
)
mcp_proxy_router = APIRouter(prefix="/mcp", tags=["mcp-gateway"])

_MCP_NAME_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._-]{1,62}$")


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _safe_json_list(raw: str | None) -> list[Any]:
    if not raw:
        return []
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, list) else []
    except json.JSONDecodeError:
        return []


async def _audit(
    db: AsyncSession,
    *,
    actor: AuthPrincipal | None,
    action: str,
    target_type: str,
    target_id: str,
    detail: Any = "",
    ip_address: str = "",
) -> None:
    detail_str = json.dumps(detail, ensure_ascii=False) if isinstance(detail, (dict, list)) else str(detail)
    await record_admin_audit(
        db,
        actor,
        action=action,
        resource_type=target_type,
        resource_name=target_id,
        detail=detail_str,
        client_ip=ip_address,
    )


def _require_global_scope(principal: AuthPrincipal, action_label: str = "此全局治理操作") -> None:
    if not principal.is_super_admin and principal.data_scope != "all":
        raise HTTPException(status_code=403, detail=f"权限不足：仅全局数据视野管理员可执行{action_label}")


def _serialize_routing_rule(r: RoutingRule) -> dict[str, Any]:
    return {
        "id": r.id,
        "name": r.name,
        "description": r.description,
        "priority": r.priority,
        "enabled": r.enabled,
        "match_model": r.match_model,
        "match_department": r.match_department,
        "match_app_id": r.match_app_id,
        "min_chars": r.min_chars,
        "require_tools": r.require_tools,
        "require_media": r.require_media,
        "target_models": [str(m).strip() for m in _safe_json_list(r.target_models_json) if str(m).strip()],
        "created_at": r.created_at.isoformat() if r.created_at else None,
    }


def _serialize_approval(a: ApprovalRequest) -> dict[str, Any]:
    return {
        "id": a.id,
        "applicant_username": a.applicant_username,
        "request_type": a.request_type,
        "app_id": a.app_id,
        "app_name": a.app_name,
        "requested_models": [str(m) for m in _safe_json_list(a.requested_models_json)],
        "requested_budget_cny": a.requested_budget_cny,
        "reason": a.reason,
        "status": a.status,
        "reviewer_username": a.reviewer_username,
        "review_note": a.review_note,
        "reviewed_at": a.reviewed_at.isoformat() if a.reviewed_at else None,
        "created_at": a.created_at.isoformat() if a.created_at else None,
    }


def _serialize_mcp_server(s: McpServer) -> dict[str, Any]:
    return {
        "id": s.id,
        "name": s.name,
        "title": s.title or s.name,
        "description": s.description,
        "transport": s.transport,
        "upstream_url": s.upstream_url,
        "has_auth_header": bool(s.auth_header_enc),
        "allowed_tools": [str(t) for t in _safe_json_list(s.allowed_tools_json)],
        "allowed_app_ids": [int(x) for x in _safe_json_list(s.allowed_app_ids_json) if str(x).isdigit()],
        "cached_tools": _safe_json_list(s.cached_tools_json),
        "call_count": s.call_count,
        "enabled": s.enabled,
        "endpoint_path": f"/mcp/{s.name}",
        "created_at": s.created_at.isoformat() if s.created_at else None,
    }


# ---------------------------------------------------------------------------
# #3 Visual Routing Rules & Ordered Fallback Chains
# ---------------------------------------------------------------------------


class RoutingRuleCreate(BaseModel):
    name: str = Field(..., min_length=1, max_length=100)
    description: str = ""
    priority: int = 10
    enabled: bool = True
    match_model: str = "*"
    match_department: str = ""
    match_app_id: int | None = None
    min_chars: int = Field(default=0, ge=0)
    require_tools: bool = False
    require_media: bool = False
    target_models: list[str] = Field(default_factory=list)


class RoutingRuleUpdate(BaseModel):
    name: str | None = Field(default=None, max_length=100)
    description: str | None = None
    priority: int | None = None
    enabled: bool | None = None
    match_model: str | None = None
    match_department: str | None = None
    match_app_id: int | None = None
    min_chars: int | None = Field(default=None, ge=0)
    require_tools: bool | None = None
    require_media: bool | None = None
    target_models: list[str] | None = None


@enterprise_router.get("/routing-rules")
async def list_routing_rules(
    principal: AuthPrincipal = Depends(require_perm("plugins:read")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    rows = (await db.execute(select(RoutingRule).order_by(RoutingRule.priority, RoutingRule.id))).scalars().all()
    if not principal.is_super_admin and principal.data_scope != "all":
        all_vks = (await db.execute(select(VirtualKey))).scalars().all()
        own_ids = {vk.id for vk in all_vks if principal.can_access_app(vk)}
        rows = [r for r in rows if r.match_app_id is not None and r.match_app_id in own_ids]
    return {"items": [_serialize_routing_rule(r) for r in rows]}


@enterprise_router.post("/routing-rules")
async def create_routing_rule(
    body: RoutingRuleCreate,
    request: Request,
    principal: AuthPrincipal = Depends(require_perm("plugins:write")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    _require_global_scope(principal, "新增路由规则")
    clean_name = body.name.strip()
    if not clean_name:
        raise HTTPException(status_code=400, detail="路由规则名称不能为空")
    targets = [m.strip() for m in body.target_models if m and m.strip()]
    if not targets:
        raise HTTPException(status_code=400, detail="请至少配置一个目标降级链模型")
    clean_app_id = body.match_app_id if (body.match_app_id is not None and body.match_app_id > 0) else None
    rec = RoutingRule(
        name=clean_name,
        description=body.description.strip(),
        priority=body.priority,
        enabled=body.enabled,
        match_model=(body.match_model or "*").strip(),
        match_department=(body.match_department or "").strip(),
        match_app_id=clean_app_id,
        min_chars=max(0, body.min_chars),
        require_tools=body.require_tools,
        require_media=body.require_media,
        target_models_json=json.dumps(targets, ensure_ascii=False),
    )
    db.add(rec)
    await db.commit()
    await db.refresh(rec)
    await create_config_snapshot(db, actor_username=principal.username, change_summary=f"新增路由规则：{rec.name}")
    await _audit(
        db,
        actor=principal,
        action="routing_rule.create",
        target_type="routing_rule",
        target_id=str(rec.id),
        detail={"name": rec.name, "targets": targets},
        ip_address=extract_client_ip(request),
    )
    return {"item": _serialize_routing_rule(rec)}


@enterprise_router.patch("/routing-rules/{rule_id}")
async def update_routing_rule(
    rule_id: int,
    body: RoutingRuleUpdate,
    request: Request,
    principal: AuthPrincipal = Depends(require_perm("plugins:write")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    _require_global_scope(principal, "更新路由规则")
    rec = await db.get(RoutingRule, rule_id)
    if rec is None:
        raise HTTPException(status_code=404, detail="路由规则不存在")
    if body.name is not None:
        clean_name = body.name.strip()
        if not clean_name:
            raise HTTPException(status_code=400, detail="路由规则名称不能为空")
        rec.name = clean_name
    if body.description is not None:
        rec.description = body.description.strip()
    if body.priority is not None:
        rec.priority = body.priority
    if body.enabled is not None:
        rec.enabled = body.enabled
    if body.match_model is not None:
        rec.match_model = body.match_model.strip() or "*"
    if body.match_department is not None:
        rec.match_department = body.match_department.strip()
    if body.match_app_id is not None:
        rec.match_app_id = body.match_app_id if body.match_app_id > 0 else None
    if body.min_chars is not None:
        rec.min_chars = max(0, body.min_chars)
    if body.require_tools is not None:
        rec.require_tools = body.require_tools
    if body.require_media is not None:
        rec.require_media = body.require_media
    if body.target_models is not None:
        targets = [m.strip() for m in body.target_models if m and m.strip()]
        if not targets:
            raise HTTPException(status_code=400, detail="目标降级链模型不能为空")
        rec.target_models_json = json.dumps(targets, ensure_ascii=False)
    await db.commit()
    await db.refresh(rec)
    await create_config_snapshot(db, actor_username=principal.username, change_summary=f"更新路由规则：{rec.name}")
    await _audit(
        db,
        actor=principal,
        action="routing_rule.update",
        target_type="routing_rule",
        target_id=str(rec.id),
        detail={"name": rec.name, "enabled": rec.enabled},
        ip_address=extract_client_ip(request),
    )
    return {"item": _serialize_routing_rule(rec)}


@enterprise_router.delete("/routing-rules/{rule_id}")
async def delete_routing_rule(
    rule_id: int,
    request: Request,
    principal: AuthPrincipal = Depends(require_perm("plugins:write")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    _require_global_scope(principal, "删除路由规则")
    rec = await db.get(RoutingRule, rule_id)
    if rec is None:
        raise HTTPException(status_code=404, detail="路由规则不存在")
    name = rec.name
    await db.delete(rec)
    await db.commit()
    await create_config_snapshot(db, actor_username=principal.username, change_summary=f"删除路由规则：{name}")
    await _audit(
        db,
        actor=principal,
        action="routing_rule.delete",
        target_type="routing_rule",
        target_id=str(rule_id),
        detail={"name": name},
        ip_address=extract_client_ip(request),
    )
    return {"ok": True}


# ---------------------------------------------------------------------------
# #4 Cost Anomaly Guard — Frozen Apps Inspection & Manual Unfreeze
# ---------------------------------------------------------------------------


@enterprise_router.get("/anomaly/frozen")
async def list_anomaly_frozen_apps(
    principal: AuthPrincipal = Depends(require_perm("plugins:read")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    items = cost_anomaly_guard_plugin.list_frozen()
    if not principal.is_super_admin and principal.data_scope != "all":
        all_vks = (await db.execute(select(VirtualKey))).scalars().all()
        own_ids = {vk.id for vk in all_vks if principal.can_access_app(vk)}
        items = [it for it in items if int(it.get("app_id") or 0) in own_ids]
    return {"items": items}


@enterprise_router.post("/anomaly/unfreeze/{app_id}")
async def unfreeze_anomaly_app(
    app_id: int,
    request: Request,
    principal: AuthPrincipal = Depends(require_perm("plugins:write")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    vk = await db.get(VirtualKey, app_id)
    if vk is None:
        raise HTTPException(status_code=404, detail="应用不存在")
    if not principal.is_super_admin and principal.data_scope != "all" and not principal.can_access_app(vk):
        raise HTTPException(status_code=403, detail="权限不足：仅全局管理员或该应用负责人可解封")
    existed = cost_anomaly_guard_plugin.unfreeze(app_id)
    await _audit(
        db,
        actor=principal,
        action="anomaly.unfreeze",
        target_type="app",
        target_id=str(app_id),
        detail={"was_frozen": existed},
        ip_address=extract_client_ip(request),
    )
    return {"ok": True, "unfrozen": existed, "app_id": app_id}


# ---------------------------------------------------------------------------
# #5 Department Budgets & FinOps Scheduled Reports
# ---------------------------------------------------------------------------


class DepartmentBudgetCreate(BaseModel):
    department: str = Field(..., min_length=1, max_length=80)
    budget_cny: float = Field(default=500.0, gt=0, le=100_000_000, allow_inf_nan=False)
    soft_budget_pct: int = Field(default=0, ge=0, le=99)
    downgrade_model: str = ""
    budget_period: str = "monthly"  # daily | monthly | total
    owner_email: str = ""
    report_schedule: str = "weekly"  # none | weekly | monthly
    enabled: bool = True


class DepartmentBudgetUpdate(BaseModel):
    budget_cny: float | None = Field(default=None, gt=0, le=100_000_000, allow_inf_nan=False)
    used_cny: float | None = Field(default=None, ge=0, le=100_000_000, allow_inf_nan=False)
    soft_budget_pct: int | None = Field(default=None, ge=0, le=99)
    downgrade_model: str | None = None
    budget_period: str | None = None
    owner_email: str | None = None
    report_schedule: str | None = None
    enabled: bool | None = None


@enterprise_router.get("/department-budgets")
async def list_department_budgets(
    days: int = Query(default=7, ge=1, le=90),
    principal: AuthPrincipal = Depends(require_perm("apps:read")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    _require_global_scope(principal, "查看部门预算池")
    rows = (await db.execute(select(DepartmentBudget).order_by(DepartmentBudget.id))).scalars().all()
    changed = False
    for row in rows:
        if await _atomic_reset_periodic_budget(db, DepartmentBudget, row):
            changed = True
    if changed:
        await db.commit()
    items = [await build_department_finops_summary(db, row, days=days) for row in rows]
    return {"items": items}


@enterprise_router.post("/department-budgets")
async def create_department_budget(
    body: DepartmentBudgetCreate,
    request: Request,
    principal: AuthPrincipal = Depends(require_perm("apps:write")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    _require_global_scope(principal, "部门预算池配置")
    dept = body.department.strip()
    if not dept:
        raise HTTPException(status_code=400, detail="部门名称不能为空")
    existing = (await db.execute(select(DepartmentBudget).where(DepartmentBudget.department == dept))).scalar_one_or_none()
    if existing is not None:
        raise HTTPException(status_code=409, detail=f"部门「{dept}」的预算池已存在")
    period = body.budget_period.strip().lower()
    if period not in {"daily", "monthly", "total"}:
        raise HTTPException(status_code=400, detail="budget_period 仅支持 daily / monthly / total")
    sched = body.report_schedule.strip().lower()
    if sched not in {"none", "weekly", "monthly"}:
        raise HTTPException(status_code=400, detail="report_schedule 仅支持 none / weekly / monthly")
    rec = DepartmentBudget(
        department=dept,
        budget_cny=body.budget_cny,
        used_cny=0.0,
        soft_budget_pct=body.soft_budget_pct,
        downgrade_model=(body.downgrade_model or "").strip()[:120],
        budget_period=period,
        budget_reset_at=datetime.now(timezone.utc),
        owner_email=body.owner_email.strip(),
        report_schedule=sched,
        enabled=body.enabled,
    )
    db.add(rec)
    try:
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise HTTPException(status_code=409, detail=f"部门「{dept}」的预算池已存在") from exc
    await db.refresh(rec)
    await _audit(
        db,
        actor=principal,
        action="dept_budget.create",
        target_type="department_budget",
        target_id=str(rec.id),
        detail={"department": dept, "budget_cny": rec.budget_cny, "period": period},
        ip_address=extract_client_ip(request),
    )
    return {"item": await build_department_finops_summary(db, rec)}


@enterprise_router.patch("/department-budgets/{dept_id}")
async def update_department_budget(
    dept_id: int,
    body: DepartmentBudgetUpdate,
    request: Request,
    principal: AuthPrincipal = Depends(require_perm("apps:write")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    _require_global_scope(principal, "修改部门预算池")
    rec = await db.get(DepartmentBudget, dept_id)
    if rec is None:
        raise HTTPException(status_code=404, detail="部门预算池不存在")
    if body.budget_cny is not None:
        if body.budget_cny <= 0:
            raise HTTPException(status_code=400, detail="预算额度必须大于 0")
        rec.budget_cny = body.budget_cny
    if body.used_cny is not None:
        rec.used_cny = max(0.0, body.used_cny)
    if body.soft_budget_pct is not None:
        rec.soft_budget_pct = max(0, min(99, int(body.soft_budget_pct)))
    if body.downgrade_model is not None:
        rec.downgrade_model = body.downgrade_model.strip()[:120]
    if body.budget_period is not None:
        norm_p = body.budget_period.strip().lower()
        if norm_p not in {"daily", "monthly", "total"}:
            raise HTTPException(status_code=400, detail="budget_period 仅支持 daily / monthly / total")
        if norm_p != rec.budget_period:
            rec.budget_period = norm_p
            rec.budget_reset_at = datetime.now(timezone.utc)
    if body.owner_email is not None:
        rec.owner_email = body.owner_email.strip()
    if body.report_schedule is not None:
        norm_s = body.report_schedule.strip().lower()
        if norm_s not in {"none", "weekly", "monthly"}:
            raise HTTPException(status_code=400, detail="report_schedule 仅支持 none / weekly / monthly")
        rec.report_schedule = norm_s
    if body.enabled is not None:
        rec.enabled = body.enabled
    await db.commit()
    await db.refresh(rec)
    await _audit(
        db,
        actor=principal,
        action="dept_budget.update",
        target_type="department_budget",
        target_id=str(rec.id),
        detail={"department": rec.department, "budget_cny": rec.budget_cny},
        ip_address=extract_client_ip(request),
    )
    return {"item": await build_department_finops_summary(db, rec)}


@enterprise_router.delete("/department-budgets/{dept_id}")
async def delete_department_budget(
    dept_id: int,
    request: Request,
    principal: AuthPrincipal = Depends(require_perm("apps:write")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    _require_global_scope(principal, "删除部门预算池")
    rec = await db.get(DepartmentBudget, dept_id)
    if rec is None:
        raise HTTPException(status_code=404, detail="部门预算池不存在")
    dept_name = rec.department
    await db.delete(rec)
    await db.commit()
    await _audit(
        db,
        actor=principal,
        action="dept_budget.delete",
        target_type="department_budget",
        target_id=str(dept_id),
        detail={"department": dept_name},
        ip_address=extract_client_ip(request),
    )
    return {"ok": True}


@enterprise_router.post("/department-budgets/{dept_id}/send-report")
async def trigger_department_finops_report(
    dept_id: int,
    request: Request,
    days: int = Query(default=7, ge=1, le=90),
    principal: AuthPrincipal = Depends(require_perm("apps:write")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    _require_global_scope(principal, "发送部门 FinOps 报表")
    rec = await db.get(DepartmentBudget, dept_id)
    if rec is None:
        raise HTTPException(status_code=404, detail="部门预算池不存在")
    res = await send_department_finops_report(db, rec, days=days)
    await _audit(
        db,
        actor=principal,
        action="dept_budget.send_report",
        target_type="department_budget",
        target_id=str(dept_id),
        detail={"department": rec.department, "days": days, "ok": res.get("ok"), "email_sent": res.get("email_sent")},
        ip_address=extract_client_ip(request),
    )
    return res


# ---------------------------------------------------------------------------
# #6 Developer Self-Service Approval Workflow
# ---------------------------------------------------------------------------


class ApprovalCreateBody(BaseModel):
    request_type: str = Field(..., pattern="^(model_grant|budget_increase)$")
    app_id: int
    requested_models: list[str] = Field(default_factory=list)
    requested_budget_cny: float | None = Field(default=None, gt=0, le=100_000_000, allow_inf_nan=False)
    reason: str = Field(default="", max_length=500)


class ApprovalReviewBody(BaseModel):
    action: str = Field(..., pattern="^(approve|reject)$")
    note: str = Field(default="", max_length=255)


@enterprise_router.get("/approvals")
async def list_approvals(
    status: str | None = Query(default=None),
    principal: AuthPrincipal = Depends(get_current_principal),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    stmt = select(ApprovalRequest).order_by(desc(ApprovalRequest.created_at), desc(ApprovalRequest.id))
    can_review = (
        principal.is_super_admin
        or (principal.data_scope == "all" and (principal.has_perm("apps:write") or principal.has_perm("apps:grant")))
    )
    if not can_review:
        stmt = stmt.where(ApprovalRequest.applicant_username == principal.username)
    if status and status in {"pending", "approved", "rejected"}:
        stmt = stmt.where(ApprovalRequest.status == status)
    rows = (await db.execute(stmt.limit(200))).scalars().all()
    pending_count = sum(1 for r in rows if r.status == "pending")
    items = []
    for r in rows:
        item = _serialize_approval(r)
        # F-09: Expose exact per-ticket review eligibility matching review_approval_request() enforcement
        if r.status != "pending":
            item["can_review_this"] = False
            item["cannot_review_reason"] = ""
        elif principal.is_super_admin:
            item["can_review_this"] = True
            item["cannot_review_reason"] = ""
        else:
            needed_perm = "apps:grant" if r.request_type == "model_grant" else "apps:write"
            if principal.data_scope != "all":
                item["can_review_this"] = False
                item["cannot_review_reason"] = "仅全局数据视野管理员可审批"
            elif r.applicant_username == principal.username:
                item["can_review_this"] = False
                item["cannot_review_reason"] = "待他人审批（安全策略禁止自批）"
            elif not principal.has_perm(needed_perm):
                item["can_review_this"] = False
                item["cannot_review_reason"] = f"缺少 {needed_perm} 权限"
            else:
                item["can_review_this"] = True
                item["cannot_review_reason"] = ""
        items.append(item)
    return {"items": items, "pending_count": pending_count, "can_review": can_review}


@enterprise_router.post("/approvals")
async def create_approval_request(
    body: ApprovalCreateBody,
    request: Request,
    principal: AuthPrincipal = Depends(require_perm("apps:read")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    if not principal.is_super_admin and not (
        principal.has_perm("apps:write") or principal.has_perm("apps:grant") or principal.data_scope == "own"
    ):
        raise HTTPException(status_code=403, detail="只读角色无权提交自助变更申请单")
    vk = await db.get(VirtualKey, body.app_id)
    if vk is None:
        raise HTTPException(status_code=404, detail="目标应用不存在")
    if not principal.can_access_app(vk):
        raise HTTPException(status_code=403, detail="无权为该应用提交申请")

    models_clean = list(dict.fromkeys(m.strip() for m in body.requested_models if m and m.strip()))
    if body.request_type == "model_grant" and not models_clean:
        raise HTTPException(status_code=400, detail="请至少选择一个待开通的模型")
    if body.request_type == "budget_increase":
        if body.requested_budget_cny is None or body.requested_budget_cny <= vk.budget_cny:
            raise HTTPException(status_code=400, detail=f"申请的新预算必须高于当前预算 ¥{vk.budget_cny:.2f}")

    rec = ApprovalRequest(
        applicant_username=principal.username,
        request_type=body.request_type,
        app_id=vk.id,
        app_name=vk.name,
        requested_models_json=json.dumps(models_clean, ensure_ascii=False),
        requested_budget_cny=body.requested_budget_cny if body.request_type == "budget_increase" else None,
        reason=body.reason.strip(),
        status="pending",
    )
    db.add(rec)
    type_cn = f"开通模型（{', '.join(models_clean)}）" if body.request_type == "model_grant" else f"预算提额至 ¥{body.requested_budget_cny}"
    # Notify only global-scope reviewers rather than broadcasting to every platform user
    from app.config import settings as _app_cfg

    reviewer_usernames: set[str] = {(_app_cfg.omnigate_admin_user or "admin").strip()}
    roles_all = (await db.execute(select(Role))).scalars().all()
    global_reviewer_roles: set[str] = set()
    for role_obj in roles_all:
        if (role_obj.data_scope or "all") != "all":
            continue
        rperms = _safe_json_list(role_obj.permissions_json)
        if role_obj.code == "super_admin" or "*" in rperms or "apps:write" in rperms or "apps:grant" in rperms:
            global_reviewer_roles.add(role_obj.code)
    if global_reviewer_roles:
        rev_users = (
            await db.execute(
                select(AdminUser.username).where(AdminUser.active.is_(True), AdminUser.role.in_(global_reviewer_roles))
            )
        ).scalars().all()
        reviewer_usernames.update(u for u in rev_users if u)
    for target_u in sorted(reviewer_usernames):
        db.add(
            InAppNotification(
                title=f"待审批工单：{principal.username} 申请为应用「{vk.name}」{type_cn}",
                content=f"申请理由：{body.reason.strip() or '无'}。请拥有应用管理权限的管理员在「企业治理中心 → 自助申请 & 审批流」处理。",
                level="info",
                category="approval",
                related_model="",
                recipient_username=target_u,
            )
        )
    await db.commit()
    await db.refresh(rec)
    await _audit(
        db,
        actor=principal,
        action="approval.create",
        target_type="approval_request",
        target_id=str(rec.id),
        detail={"app_id": vk.id, "type": rec.request_type, "models": models_clean, "budget": rec.requested_budget_cny},
        ip_address=extract_client_ip(request),
    )
    return {"item": _serialize_approval(rec)}


@enterprise_router.post("/approvals/{req_id}/review")
async def review_approval_request(
    req_id: int,
    body: ApprovalReviewBody,
    request: Request,
    principal: AuthPrincipal = Depends(get_current_principal),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    rec = await db.get(ApprovalRequest, req_id)
    if rec is None:
        raise HTTPException(status_code=404, detail="审批工单不存在")
    needed_perm = "apps:grant" if rec.request_type == "model_grant" else "apps:write"
    if not principal.is_super_admin and not principal.has_perm(needed_perm):
        raise HTTPException(status_code=403, detail=f"权限不足：审批该类型工单需要 {needed_perm} 权限")
    if not principal.is_super_admin and principal.data_scope != "all":
        raise HTTPException(status_code=403, detail="权限不足：仅全局数据视野管理员可审批工单")
    if not principal.is_super_admin and rec.applicant_username == principal.username:
        raise HTTPException(status_code=403, detail="安全策略：不允许审批自己提交的申请工单")
    if rec.status != "pending":
        raise HTTPException(status_code=409, detail=f"该工单已处理（当前状态：{rec.status}）")

    vk = await db.get(VirtualKey, rec.app_id)
    if body.action == "approve" and vk is None:
        raise HTTPException(status_code=404, detail="关联应用已被删除，无法批准生效")

    next_status = "approved" if body.action == "approve" else "rejected"
    reviewed_now = datetime.now(timezone.utc)
    note_clean = body.note.strip()
    claim_res = await db.execute(
        update(ApprovalRequest)
        .where(ApprovalRequest.id == req_id, ApprovalRequest.status == "pending")
        .values(
            status=next_status,
            reviewer_username=principal.username,
            review_note=note_clean,
            reviewed_at=reviewed_now,
        )
    )
    if (claim_res.rowcount or 0) != 1:
        await db.rollback()
        raise HTTPException(status_code=409, detail="该工单已被其他管理员并发处理")

    if next_status == "approved" and vk is not None:
        if rec.request_type == "budget_increase" and rec.requested_budget_cny is not None:
            vk.budget_cny = max(float(vk.budget_cny or 0.0), float(rec.requested_budget_cny))
        elif rec.request_type == "model_grant":
            req_models = list(
                dict.fromkeys(str(m).strip() for m in _safe_json_list(rec.requested_models_json) if str(m).strip())
            )
            existing_grants = {g.model_name: g for g in (vk.model_grants or [])}
            for m in req_models:
                if m in existing_grants:
                    existing_grants[m].enabled = True
                else:
                    db.add(AppModelGrant(app_id=vk.id, model_name=m, enabled=True))
            # Sync legacy allowed_models column whenever restricted or explicit list
            if (vk.model_access_mode or "all") == "restricted" or (vk.allowed_models and vk.allowed_models.strip() != "*"):
                cur_set = [x.strip() for x in (vk.allowed_models or "").split(",") if x.strip() and x.strip() != "*"]
                for m in req_models:
                    if m not in cur_set:
                        cur_set.append(m)
                vk.allowed_models = ",".join(cur_set)

    # Notify applicant via in-app notification
    action_cn = "已通过并自动生效" if next_status == "approved" else "已被驳回"
    type_cn = "模型开通申请" if rec.request_type == "model_grant" else "预算提额申请"
    db.add(
        InAppNotification(
            title=f"审批通知：应用「{rec.app_name}」的{type_cn}{action_cn}",
            content=f"审批人：{principal.username}；备注：{note_clean or '无'}",
            level="info" if next_status == "approved" else "warning",
            category="approval",
            related_model="",
            recipient_username=rec.applicant_username,
        )
    )
    await db.commit()
    await db.refresh(rec)

    await _audit(
        db,
        actor=principal,
        action=f"approval.{rec.status}",
        target_type="approval_request",
        target_id=str(rec.id),
        detail={"app_id": rec.app_id, "type": rec.request_type, "note": rec.review_note},
        ip_address=extract_client_ip(request),
    )
    return {"item": _serialize_approval(rec)}


# ---------------------------------------------------------------------------
# #7 Enterprise SSO (OIDC / Feishu / DingTalk / WeCom)
# ---------------------------------------------------------------------------


class SsoSettingsUpdate(BaseModel):
    enabled: bool = False
    provider_type: str = "oidc"
    display_name: str = ""
    client_id: str = ""
    client_secret: str | None = None
    authorize_url: str = ""
    token_url: str = ""
    userinfo_url: str = ""
    redirect_uri: str = ""
    scope: str = ""
    default_role: str = "developer"
    auto_create_user: bool = True


@enterprise_public_router.get("/providers")
async def get_public_sso_providers(db: AsyncSession = Depends(get_db)) -> dict[str, Any]:
    cfg = await load_sso_config(db, mask_secret=True)
    return {
        "enabled": bool(cfg.get("configured")),
        "provider_type": cfg.get("provider_type"),
        "display_name": cfg.get("display_name"),
        "presets": SSO_PRESETS,
    }


@enterprise_public_router.get("/login")
async def start_sso_login(
    redirect: bool = Query(default=False),
    db: AsyncSession = Depends(get_db),
) -> Any:
    cfg = await load_sso_config(db, mask_secret=False)
    if not cfg.get("configured"):
        raise HTTPException(status_code=400, detail="企业 SSO 尚未启用或未完成配置")
    state = issue_sso_state()
    url = build_sso_authorize_url(cfg, state)
    if redirect:
        return RedirectResponse(url=url, status_code=302)
    return {"authorize_url": url, "state": state}


@enterprise_public_router.get("/callback")
async def sso_callback(
    request: Request,
    code: str = Query(...),
    state: str = Query(...),
    format: str = Query(default="redirect"),
    db: AsyncSession = Depends(get_db),
) -> Any:
    from app.config import settings as _app_settings

    if not consume_sso_state(state):
        raise HTTPException(status_code=400, detail="SSO 登录状态已过期或非法，请重试")
    cfg = await load_sso_config(db, mask_secret=False)
    if not cfg.get("configured"):
        raise HTTPException(status_code=400, detail="企业 SSO 未配置")
    try:
        user_info = await exchange_sso_code_for_user(cfg, code)
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"SSO 身份验证失败：{exc}") from exc

    uname = str(user_info["username"])
    sso_email = str(user_info.get("email") or "").strip().lower()
    derived_from_email = bool(user_info.get("derived_from_email"))
    db_user = None
    if not derived_from_email:
        db_user = (await db.execute(select(AdminUser).where(AdminUser.username == uname))).scalar_one_or_none()
        if db_user is not None:
            local_email = (db_user.email or "").strip().lower()
            db_role_row = (await db.execute(select(Role).where(Role.code == db_user.role))).scalar_one_or_none()
            db_role_perms = _safe_json_list(db_role_row.permissions_json) if db_role_row is not None else []
            is_priv_or_mfa = (
                (db_user.role or "").strip().lower() in {"super_admin", "admin"}
                or "*" in db_role_perms
                or "rbac:manage" in db_role_perms
                or bool(getattr(db_user, "totp_enabled", False))
            )
            if is_priv_or_mfa:
                if not sso_email or not local_email or local_email != sso_email:
                    raise HTTPException(
                        status_code=409,
                        detail="安全策略：高权限或已开启 MFA 的本地账号必须先绑定与 SSO 一致的邮箱才允许关联登录",
                    )
            elif local_email and (not sso_email or local_email != sso_email):
                raise HTTPException(
                    status_code=409,
                    detail="SSO 邮箱与本地同名账号绑定邮箱不一致或缺失，为防止账号冲突已拒绝登录，请联系管理员核对",
                )
    if db_user is None and sso_email:
        email_matches = (
            await db.execute(select(AdminUser).where(func.lower(AdminUser.email) == sso_email).limit(2))
        ).scalars().all()
        if len(email_matches) > 1:
            raise HTTPException(status_code=409, detail="该邮箱绑定了多个本地账号，请联系管理员手动指定映射")
        db_user = email_matches[0] if email_matches else None
        if db_user is None and derived_from_email:
            # Avoid silently logging into an existing local account via email local-part collision
            collided = (await db.execute(select(AdminUser).where(AdminUser.username == uname))).scalar_one_or_none()
            if collided is not None:
                raise HTTPException(
                    status_code=409,
                    detail="SSO 邮箱前缀与已有本地账号冲突且邮箱未匹配，请联系管理员绑定邮箱后再登录",
                )

    if db_user is None:
        if uname.lower() == (_app_settings.omnigate_admin_user or "admin").strip().lower():
            raise HTTPException(status_code=403, detail="安全策略：禁止通过 SSO 自动创建与系统根管理员同名的账号")
        if not cfg.get("auto_create_user", True):
            raise HTTPException(status_code=403, detail=f"用户 {uname} 未在 OmniGate 注册，请联系管理员开通")
        safe_def_role = str(cfg.get("default_role") or "developer").strip()
        role_row = (await db.execute(select(Role).where(Role.code == safe_def_role))).scalar_one_or_none()
        if (
            safe_def_role.lower() in {"super_admin", "admin"}
            or role_row is None
            or "*" in _safe_json_list(role_row.permissions_json)
        ):
            safe_def_role = "developer"
        db_user = AdminUser(
            username=uname,
            display_name=user_info.get("display_name") or uname,
            email=user_info.get("email") or "",
            password_hash=hash_password(secrets.token_urlsafe(24)),
            role=safe_def_role,
            active=True,
            last_login_at=datetime.now(timezone.utc),
        )
        db.add(db_user)
        try:
            await db.commit()
            await db.refresh(db_user)
        except IntegrityError as exc:
            await db.rollback()
            raise HTTPException(status_code=409, detail="SSO 账号并发创建冲突，请重试登录") from exc
    else:
        if not db_user.active:
            raise HTTPException(status_code=403, detail="该账号已被停用，请联系管理员")
        db_user.last_login_at = datetime.now(timezone.utc)
        if user_info.get("email") and not db_user.email:
            db_user.email = user_info["email"]
        await db.commit()

    principal = await resolve_principal_from_username(db_user.username, db_user.role, db, is_env_root=False)
    token, expires_in = create_admin_token(
        db_user.username,
        role=principal.role_code,
        token_version=int(getattr(db_user, "token_version", 1) or 1),
    )
    await record_admin_audit(
        db,
        principal,
        action="auth.sso_login",
        resource_type="auth",
        resource_name=db_user.username,
        detail=f"provider={cfg.get('provider_type', 'oidc')}",
        request=request,
    )
    if format == "json":
        return {"token": token, "expires_in": expires_in, "user": principal.to_dict()}
    return RedirectResponse(url=f"/#sso_token={token}", status_code=302)


@enterprise_router.get("/settings/sso")
async def get_sso_settings(
    _: AuthPrincipal = Depends(require_super_admin),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    cfg = await load_sso_config(db, mask_secret=True)
    return {"config": cfg, "presets": SSO_PRESETS}


@enterprise_router.put("/settings/sso")
async def update_sso_settings(
    body: SsoSettingsUpdate,
    request: Request,
    principal: AuthPrincipal = Depends(require_super_admin),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    saved = await save_sso_config(db, body.model_dump())
    await _audit(
        db,
        actor=principal,
        action="sso.update",
        target_type="system_setting",
        target_id="sso_config",
        detail={"enabled": saved["enabled"], "provider_type": saved["provider_type"]},
        ip_address=extract_client_ip(request),
    )
    return {"config": saved}


# ---------------------------------------------------------------------------
# #8 OpenTelemetry (OTLP/HTTP JSON) Settings
# ---------------------------------------------------------------------------


class OTelSettingsUpdate(BaseModel):
    enabled: bool = False
    endpoint: str = ""
    service_name: str = "omnigate-gateway"
    headers: str = ""


@enterprise_router.get("/settings/otel")
async def get_otel_settings(
    principal: AuthPrincipal = Depends(require_perm("plugins:read")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    _require_global_scope(principal, "查看 OTel 链路导出配置")
    await otel_exporter.sync_from_db(db)
    return {"config": otel_exporter.get_config()}


@enterprise_router.put("/settings/otel")
async def update_otel_settings(
    body: OTelSettingsUpdate,
    request: Request,
    principal: AuthPrincipal = Depends(require_perm("plugins:write")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    _require_global_scope(principal, "修改 OTel 链路导出配置")
    if body.endpoint.strip():
        await validate_upstream_base_url_async(body.endpoint.strip())
    saved = await otel_exporter.save_config(db, body.model_dump())
    from app.core.cluster import cluster_manager

    await cluster_manager.broadcast_reload("otel")
    await _audit(
        db,
        actor=principal,
        action="otel.update",
        target_type="system_setting",
        target_id="otel_config",
        detail={"enabled": saved["enabled"], "endpoint": saved["endpoint"]},
        ip_address=extract_client_ip(request),
    )
    return {"config": saved}


# ---------------------------------------------------------------------------
# #9 Online Traffic Quality Sampling & Automated Judge
# ---------------------------------------------------------------------------


class QualityEvalConfigUpdate(BaseModel):
    enabled: bool = False
    sample_rate: float = Field(default=0.05, ge=0.0, le=1.0, allow_inf_nan=False)
    judge_model: str = "heuristic"
    min_score_alert: float = Field(default=3.0, ge=1.0, le=5.0, allow_inf_nan=False)


class QualityEvalRunBody(BaseModel):
    logical_model: str
    provider_name: str = "manual"
    prompt: str
    response: str


@enterprise_router.get("/settings/quality-eval")
async def get_quality_eval_settings(
    _: AuthPrincipal = Depends(require_perm("plugins:read")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    await quality_judge.sync_from_db(db)
    return {"config": quality_judge.get_config()}


@enterprise_router.put("/settings/quality-eval")
async def update_quality_eval_settings(
    body: QualityEvalConfigUpdate,
    request: Request,
    principal: AuthPrincipal = Depends(require_perm("plugins:write")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    _require_global_scope(principal, "修改线上质量抽检配置")
    saved = await quality_judge.save_config(db, body.model_dump())
    from app.core.cluster import cluster_manager

    await cluster_manager.broadcast_reload("quality")
    await _audit(
        db,
        actor=principal,
        action="quality_eval.update",
        target_type="system_setting",
        target_id="quality_eval_config",
        detail=saved,
        ip_address=extract_client_ip(request),
    )
    return {"config": saved}


@enterprise_router.get("/quality-evals")
async def list_quality_evals(
    limit: int = Query(default=50, ge=1, le=200),
    principal: AuthPrincipal = Depends(require_perm("logs:read")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    if not principal.is_super_admin and principal.data_scope != "all":
        return {"items": [], "by_model": [], "config": quality_judge.get_config()}
    rows = (
        await db.execute(select(QualityEvalRecord).order_by(desc(QualityEvalRecord.created_at), desc(QualityEvalRecord.id)).limit(limit))
    ).scalars().all()
    agg_rows = (
        await db.execute(
            select(
                QualityEvalRecord.logical_model,
                func.count(QualityEvalRecord.id),
                func.avg(QualityEvalRecord.score),
                func.min(QualityEvalRecord.score),
            )
            .group_by(QualityEvalRecord.logical_model)
            .order_by(desc(func.count(QualityEvalRecord.id)))
        )
    ).all()
    summary = [
        {
            "logical_model": r[0],
            "sample_count": int(r[1] or 0),
            "avg_score": round(float(r[2] or 0.0), 2),
            "min_score": round(float(r[3] or 0.0), 2),
        }
        for r in agg_rows
    ]
    from app.core.log_storage import log_storage

    detail_docs = await log_storage.load_detail_docs(
        "quality_eval_details",
        [r.request_id for r in rows if getattr(r, "detail_ref", "")],
    )
    items = []
    for r in rows:
        ext = detail_docs.get(r.request_id) or {}
        dims = ext.get("dimensions") if isinstance(ext.get("dimensions"), dict) else (
            json.loads(r.dimensions_json) if r.dimensions_json else {}
        )
        items.append(
            {
                "id": r.id,
                "request_id": r.request_id,
                "logical_model": r.logical_model,
                "provider_name": r.provider_name,
                "judge_model": r.judge_model,
                "score": r.score,
                "dimensions": dims,
                "reason": str(ext.get("reason") or r.reason or ""),
                "prompt_preview": str(ext.get("prompt_preview") or r.prompt_preview or ""),
                "response_preview": str(ext.get("response_preview") or r.response_preview or ""),
                "detail_ref": getattr(r, "detail_ref", "") or "",
                "created_at": r.created_at.isoformat() if r.created_at else None,
            }
        )
    return {"items": items, "by_model": summary, "config": quality_judge.get_config()}


@enterprise_router.post("/quality-evals/run")
async def run_manual_quality_eval(
    body: QualityEvalRunBody,
    principal: AuthPrincipal = Depends(require_perm("plugins:write")),
) -> dict[str, Any]:
    _require_global_scope(principal, "手动触发模型质量评测")
    clean_model = body.logical_model.strip()
    if not clean_model:
        raise HTTPException(status_code=400, detail="被测模型名称不能为空")
    req_id = f"eval_{uuid.uuid4().hex[:10]}"
    await quality_judge.evaluate_and_record(
        request_id=req_id,
        logical_model=clean_model,
        provider_name=body.provider_name.strip() or "manual",
        prompt=body.prompt,
        response=body.response,
    )
    return {"ok": True, "request_id": req_id}


# ---------------------------------------------------------------------------
# #10 MCP Tool Gateway Management & JSON-RPC 2.0 Proxy
# ---------------------------------------------------------------------------


class McpServerCreate(BaseModel):
    name: str = Field(..., min_length=2, max_length=64)
    title: str = ""
    description: str = ""
    transport: str = "streamable_http"
    upstream_url: str
    auth_header: str = ""
    allowed_tools: list[str] = Field(default_factory=lambda: ["*"])
    allowed_app_ids: list[int] = Field(default_factory=list)
    enabled: bool = True


class McpServerUpdate(BaseModel):
    title: str | None = None
    description: str | None = None
    transport: str | None = None
    upstream_url: str | None = None
    auth_header: str | None = None
    allowed_tools: list[str] | None = None
    allowed_app_ids: list[int] | None = None
    enabled: bool | None = None


@enterprise_router.get("/mcp-servers")
async def list_mcp_servers(
    principal: AuthPrincipal = Depends(require_perm("plugins:read")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    _require_global_scope(principal, "查看托管 MCP 服务列表")
    rows = (await db.execute(select(McpServer).order_by(McpServer.id))).scalars().all()
    return {"items": [_serialize_mcp_server(r) for r in rows]}


@enterprise_router.post("/mcp-servers")
async def create_mcp_server(
    body: McpServerCreate,
    request: Request,
    principal: AuthPrincipal = Depends(require_perm("plugins:write")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    _require_global_scope(principal, "注册托管 MCP 服务")
    name = body.name.strip()
    if not _MCP_NAME_RE.match(name):
        raise HTTPException(status_code=400, detail="MCP 服务标识仅支持字母、数字、点、横线和下划线（2-64位）")
    exists = (await db.execute(select(McpServer).where(McpServer.name == name))).scalar_one_or_none()
    if exists is not None:
        raise HTTPException(status_code=409, detail=f"MCP 服务「{name}」已存在")
    url = body.upstream_url.strip()
    if not url:
        raise HTTPException(status_code=400, detail="上游 MCP URL 不能为空")
    await validate_upstream_base_url_async(url)
    if "\r" in body.auth_header or "\n" in body.auth_header:
        raise HTTPException(status_code=400, detail="鉴权请求头不能包含换行符")
    clean_app_ids = [int(x) for x in body.allowed_app_ids]
    if any(x <= 0 for x in clean_app_ids):
        raise HTTPException(status_code=400, detail="allowed_app_ids 必须全部为正整数")
    tools = [t.strip() for t in body.allowed_tools if t and t.strip()]
    rec = McpServer(
        name=name,
        title=(body.title or name).strip(),
        description=body.description.strip(),
        transport=body.transport if body.transport in {"streamable_http", "sse"} else "streamable_http",
        upstream_url=url,
        auth_header_enc=encrypt_secret(body.auth_header.strip()) if body.auth_header.strip() else "",
        allowed_tools_json=json.dumps(tools, ensure_ascii=False),
        allowed_app_ids_json=json.dumps(clean_app_ids, ensure_ascii=False),
        enabled=body.enabled,
    )
    db.add(rec)
    try:
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise HTTPException(status_code=409, detail=f"MCP 服务「{name}」已存在") from exc
    await db.refresh(rec)
    await _audit(
        db,
        actor=principal,
        action="mcp_server.create",
        target_type="mcp_server",
        target_id=str(rec.id),
        detail={"name": rec.name, "upstream_url": rec.upstream_url},
        ip_address=extract_client_ip(request),
    )
    return {"item": _serialize_mcp_server(rec)}


@enterprise_router.patch("/mcp-servers/{server_id}")
async def update_mcp_server(
    server_id: int,
    body: McpServerUpdate,
    request: Request,
    principal: AuthPrincipal = Depends(require_perm("plugins:write")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    _require_global_scope(principal, "修改托管 MCP 服务")
    rec = await db.get(McpServer, server_id)
    if rec is None:
        raise HTTPException(status_code=404, detail="MCP 服务不存在")
    if body.title is not None:
        rec.title = body.title.strip()
    if body.description is not None:
        rec.description = body.description.strip()
    if body.transport is not None and body.transport in {"streamable_http", "sse"}:
        rec.transport = body.transport
    if body.upstream_url is not None:
        from urllib.parse import urlsplit

        url = body.upstream_url.strip()
        if not url:
            raise HTTPException(status_code=400, detail="上游 MCP URL 不能为空")
        await validate_upstream_base_url_async(url)
        old_p = urlsplit(rec.upstream_url or "")
        new_p = urlsplit(url)
        origin_changed = (old_p.scheme.lower(), old_p.netloc.lower()) != (new_p.scheme.lower(), new_p.netloc.lower())
        rec.upstream_url = url
        # Never forward previously stored Authorization secrets to a different upstream host
        if origin_changed and body.auth_header is None:
            rec.auth_header_enc = ""
    if body.auth_header is not None:
        if "\r" in body.auth_header or "\n" in body.auth_header:
            raise HTTPException(status_code=400, detail="鉴权请求头不能包含换行符")
        rec.auth_header_enc = encrypt_secret(body.auth_header.strip()) if body.auth_header.strip() else ""
    if body.allowed_tools is not None:
        tools = [t.strip() for t in body.allowed_tools if t and t.strip()]
        rec.allowed_tools_json = json.dumps(tools, ensure_ascii=False)
    if body.allowed_app_ids is not None:
        clean_app_ids = [int(x) for x in body.allowed_app_ids]
        if any(x <= 0 for x in clean_app_ids):
            raise HTTPException(status_code=400, detail="allowed_app_ids 必须全部为正整数")
        rec.allowed_app_ids_json = json.dumps(clean_app_ids, ensure_ascii=False)
    if body.enabled is not None:
        rec.enabled = body.enabled
    await db.commit()
    await db.refresh(rec)
    await _audit(
        db,
        actor=principal,
        action="mcp_server.update",
        target_type="mcp_server",
        target_id=str(rec.id),
        detail={"name": rec.name, "enabled": rec.enabled},
        ip_address=extract_client_ip(request),
    )
    return {"item": _serialize_mcp_server(rec)}


@enterprise_router.delete("/mcp-servers/{server_id}")
async def delete_mcp_server(
    server_id: int,
    request: Request,
    principal: AuthPrincipal = Depends(require_perm("plugins:write")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    _require_global_scope(principal, "删除托管 MCP 服务")
    rec = await db.get(McpServer, server_id)
    if rec is None:
        raise HTTPException(status_code=404, detail="MCP 服务不存在")
    name = rec.name
    await db.delete(rec)
    await db.commit()
    await _audit(
        db,
        actor=principal,
        action="mcp_server.delete",
        target_type="mcp_server",
        target_id=str(server_id),
        detail={"name": name},
        ip_address=extract_client_ip(request),
    )
    return {"ok": True}


def _parse_mcp_response_body(resp: Any, rpc_id: Any) -> Any:
    """Parse Streamable HTTP MCP responses (application/json or text/event-stream SSE)."""
    hdrs = getattr(resp, "headers", None) or {}
    ctype = str(hdrs.get("content-type") or "").lower()
    if "text/event-stream" in ctype:
        last_obj: Any = None
        for line in resp.text.splitlines():
            if not line.startswith("data:"):
                continue
            raw = line[5:].strip()
            if not raw or raw == "[DONE]":
                continue
            try:
                parsed = json.loads(raw)
            except json.JSONDecodeError:
                continue
            if isinstance(parsed, dict) and ("result" in parsed or "error" in parsed or parsed.get("id") == rpc_id):
                last_obj = parsed
        if last_obj is not None:
            return last_obj
        return {"jsonrpc": "2.0", "id": rpc_id, "error": {"code": -32000, "message": resp.text[:300] or "SSE 流中无有效 JSON-RPC 帧"}}
    try:
        return resp.json()
    except Exception:
        return {"jsonrpc": "2.0", "id": rpc_id, "error": {"code": -32000, "message": resp.text[:300]}}


@enterprise_router.post("/mcp-servers/{server_id}/probe")
async def probe_mcp_server_tools(
    server_id: int,
    principal: AuthPrincipal = Depends(require_perm("plugins:write")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    _require_global_scope(principal, "探测托管 MCP 服务工具列表")
    rec = await db.get(McpServer, server_id)
    if rec is None:
        raise HTTPException(status_code=404, detail="MCP 服务不存在")
    await validate_upstream_base_url_async(rec.upstream_url)
    headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
    if rec.auth_header_enc:
        auth_val = decrypt_secret(rec.auth_header_enc)
        if auth_val:
            headers["Authorization"] = auth_val
    client = get_http_client()
    try:
        resp = await client.post(
            rec.upstream_url,
            headers=headers,
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
            timeout=httpx.Timeout(12.0),
        )
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"连接上游 MCP 服务失败：{exc}") from exc

    if resp.status_code >= 400:
        raise HTTPException(status_code=502, detail=f"上游 MCP 返回异常 HTTP {resp.status_code}: {resp.text[:200]}")

    data = _parse_mcp_response_body(resp, 1)
    if isinstance(data, dict) and data.get("error") and "result" not in data:
        raise HTTPException(status_code=502, detail=f"上游 MCP 返回错误：{data['error']}")
    res_obj = data.get("result") if isinstance(data, dict) else None
    tools = res_obj.get("tools") if isinstance(res_obj, dict) else []
    if not isinstance(tools, list):
        tools = []
    normalized = [
        {"name": str(t.get("name", "")), "description": str(t.get("description", ""))[:160]}
        for t in tools
        if isinstance(t, dict) and t.get("name")
    ]
    rec.cached_tools_json = json.dumps(normalized, ensure_ascii=False)
    await db.commit()
    return {"ok": True, "tools": normalized, "item": _serialize_mcp_server(rec)}


@mcp_proxy_router.post("/{server_name}")
async def proxy_mcp_jsonrpc(
    server_name: str,
    request: Request,
    authorization: str | None = Header(default=None),
    x_omnigate_user: str | None = Header(default=None, alias="X-OmniGate-User"),
    x_omnigate_trace_id: str | None = Header(default=None, alias="X-OmniGate-Trace-Id"),
    x_omnigate_tags: str | None = Header(default=None, alias="X-OmniGate-Tags"),
    x_omnigate_project: str | None = Header(default=None, alias="X-OmniGate-Project"),
    traceparent: str | None = Header(default=None, alias="traceparent"),
    mcp_session_id: str | None = Header(default=None, alias="Mcp-Session-Id"),
    db: AsyncSession = Depends(get_db),
) -> Response:
    t0 = time.monotonic()
    req_id = f"mcp_{uuid.uuid4().hex[:12]}"
    client_ip = extract_client_ip(request)
    caller_user = (x_omnigate_user or "").strip()[:120]
    caller_trace_id = (x_omnigate_trace_id or traceparent or "").strip()[:128]
    raw_tags = [t.strip() for t in (x_omnigate_tags or "").split(",") if t.strip()]
    if x_omnigate_project and x_omnigate_project.strip():
        pt = f"project:{x_omnigate_project.strip()}"
        if pt not in raw_tags:
            raw_tags.insert(0, pt)
    cost_tags_str = ",".join(raw_tags)[:255]

    # 1. Authenticate caller via OmniGate App Key (with expiration & IP whitelist parity)
    if not authorization or not authorization.lower().startswith("bearer "):
        return JSONResponse(
            status_code=401,
            content={"jsonrpc": "2.0", "id": None, "error": {"code": -32001, "message": "缺少有效的 OmniGate App Key"}},
        )
    raw_key = authorization[7:].strip()
    if not raw_key or raw_key.startswith("sha256:"):
        return JSONResponse(
            status_code=401,
            content={"jsonrpc": "2.0", "id": None, "error": {"code": -32001, "message": "无效的 OmniGate App Key"}},
        )
    key_h = hash_app_key(raw_key)
    vk = (
        await db.execute(
            select(VirtualKey).where(
                or_(
                    VirtualKey.key_hash == key_h,
                    VirtualKey.secondary_key_hash == key_h,
                    VirtualKey.key_value == raw_key,
                    VirtualKey.key_value == f"sha256:{key_h}",
                )
            )
        )
    ).scalar_one_or_none()
    if vk is None or not vk.active:
        return JSONResponse(
            status_code=401,
            content={"jsonrpc": "2.0", "id": None, "error": {"code": -32001, "message": "无效或已停用的 App Key"}},
        )
    # B14: Verify R1 dual-key grace period expiry when authenticated via secondary_key_hash
    is_primary_mcp = (
        (vk.key_hash and vk.key_hash == key_h)
        or vk.key_value == raw_key
        or vk.key_value == f"sha256:{key_h}"
    )
    if not is_primary_mcp and getattr(vk, "secondary_key_hash", "") == key_h:
        sec_exp = getattr(vk, "secondary_key_expires_at", None)
        if sec_exp is None:
            return JSONResponse(
                status_code=401,
                content={"jsonrpc": "2.0", "id": None, "error": {"code": -32001, "message": "旧 App Key 已失效"}},
            )
        sec_exp_utc = sec_exp if sec_exp.tzinfo else sec_exp.replace(tzinfo=timezone.utc)
        if sec_exp_utc <= datetime.now(timezone.utc):
            return JSONResponse(
                status_code=401,
                content={"jsonrpc": "2.0", "id": None, "error": {"code": -32001, "message": "旧 App Key 宽限期已过"}},
            )
    if vk.expires_at is not None:
        exp = vk.expires_at if vk.expires_at.tzinfo else vk.expires_at.replace(tzinfo=timezone.utc)
        if exp <= datetime.now(timezone.utc):
            return JSONResponse(
                status_code=401,
                content={"jsonrpc": "2.0", "id": None, "error": {"code": -32001, "message": f"应用「{vk.name}」的 App Key 已过期"}},
            )
    if (vk.ip_whitelist or "").strip() and not _is_ip_allowed(client_ip, vk.ip_whitelist):
        return JSONResponse(
            status_code=403,
            content={"jsonrpc": "2.0", "id": None, "error": {"code": -32003, "message": f"来源 IP ({client_ip or 'unknown'}) 不在应用白名单内"}},
        )

    # 2. Load MCP server
    server = (await db.execute(select(McpServer).where(McpServer.name == server_name))).scalar_one_or_none()
    if server is None or not server.enabled:
        return JSONResponse(
            status_code=404,
            content={"jsonrpc": "2.0", "id": None, "error": {"code": -32004, "message": f"MCP 服务「{server_name}」不存在或已禁用"}},
        )

    # 3. Check App ACL
    allowed_apps = [int(x) for x in _safe_json_list(server.allowed_app_ids_json) if isinstance(x, int) and x > 0]
    if allowed_apps and vk.id not in allowed_apps:
        return JSONResponse(
            status_code=403,
            content={"jsonrpc": "2.0", "id": None, "error": {"code": -32003, "message": f"应用「{vk.name}」无权访问 MCP 服务「{server_name}」"}},
        )

    # 4. Parse JSON-RPC 2.0 body & enforce tool whitelist
    try:
        payload = await request.json()
    except Exception:
        return JSONResponse(
            status_code=400,
            content={"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "JSON-RPC 请求体解析失败"}},
        )
    if not isinstance(payload, dict):
        return JSONResponse(
            status_code=400,
            content={"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "无效的 JSON-RPC 请求对象"}},
        )
    rpc_id = payload.get("id")
    rpc_method = str(payload.get("method") or "").strip()
    tool_name = str((payload.get("params") or {}).get("name") or "").strip() if isinstance(payload.get("params"), dict) else ""

    allowed_tools = [str(t).strip() for t in _safe_json_list(server.allowed_tools_json) if str(t).strip()]
    if rpc_method == "tools/call" and "*" not in allowed_tools and tool_name not in allowed_tools:
        elapsed_ms = int((time.monotonic() - t0) * 1000)
        db.add(
            AuditLog(
                request_id=req_id,
                key_value=vk.key_masked or vk.key_value,
                logical_model=f"mcp:{server.name}",
                provider_name=f"MCP/{server.title or server.name}",
                status_code=403,
                tags=f"mcp,tool:{tool_name},blocked,mcp_tool_forbidden"[:255],
                total_ms=elapsed_ms,
                department=vk.department or "",
                caller_user=caller_user,
                caller_trace_id=caller_trace_id,
                cost_tags=cost_tags_str,
                prompt_preview=f"MCP {rpc_method} ({tool_name}) [BLOCKED]"[:240],
            )
        )
        await db.commit()
        return JSONResponse(
            status_code=403,
            content={
                "jsonrpc": "2.0",
                "id": rpc_id,
                "error": {"code": -32003, "message": f"工具「{tool_name}」不在 MCP 服务「{server_name}」允许白名单内"},
            },
        )

    # 5. Forward to upstream MCP server (Streamable HTTP spec: JSON + SSE + Mcp-Session-Id + 202/204)
    try:
        await validate_upstream_base_url_async(server.upstream_url)
    except HTTPException as exc:
        return JSONResponse(
            status_code=400,
            content={"jsonrpc": "2.0", "id": rpc_id, "error": {"code": -32002, "message": str(exc.detail)}},
        )
    fwd_headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
    if mcp_session_id:
        clean_sess = mcp_session_id.replace("\r", "").replace("\n", "").strip()[:256]
        if clean_sess:
            fwd_headers["Mcp-Session-Id"] = clean_sess
    if server.auth_header_enc:
        auth_val = decrypt_secret(server.auth_header_enc)
        if auth_val:
            fwd_headers["Authorization"] = auth_val

    status_code = 200
    err_code = ""
    resp_body: Any = None
    out_headers: dict[str, str] = {}
    empty_ack = False
    try:
        client = get_http_client()
        up_resp = await client.post(
            server.upstream_url,
            headers=fwd_headers,
            json=payload,
            timeout=httpx.Timeout(30.0),
        )
        status_code = up_resp.status_code
        up_hdrs = getattr(up_resp, "headers", None) or {}
        up_sess = up_hdrs.get("mcp-session-id")
        if up_sess:
            clean_up_sess = str(up_sess).replace("\r", "").replace("\n", "").strip()[:256]
            if clean_up_sess:
                out_headers["Mcp-Session-Id"] = clean_up_sess
        up_content = getattr(up_resp, "content", b"")
        if status_code in {202, 204} and not up_content:
            empty_ack = True
        else:
            resp_body = _parse_mcp_response_body(up_resp, rpc_id)
        # Filter tools/list results against allowed_tools whitelist
        if (
            not empty_ack
            and status_code == 200
            and rpc_method == "tools/list"
            and "*" not in allowed_tools
            and isinstance(resp_body, dict)
            and isinstance(resp_body.get("result"), dict)
            and isinstance(resp_body["result"].get("tools"), list)
        ):
            resp_body["result"]["tools"] = [
                t for t in resp_body["result"]["tools"] if isinstance(t, dict) and str(t.get("name") or "").strip() in allowed_tools
            ]
    except Exception as exc:
        status_code = 502
        err_code = "mcp_upstream_error"
        resp_body = {"jsonrpc": "2.0", "id": rpc_id, "error": {"code": -32002, "message": f"上游 MCP 不可达：{exc}"}}

    elapsed_ms = int((time.monotonic() - t0) * 1000)
    await db.execute(
        update(McpServer).where(McpServer.id == server.id).values(call_count=func.coalesce(McpServer.call_count, 0) + 1)
    )
    tags_raw = f"mcp,{rpc_method}" + (f",tool:{tool_name}" if tool_name else "") + (f",{err_code}" if err_code else "")
    preview_raw = f"MCP {rpc_method}" + (f" ({tool_name})" if tool_name else "")
    db.add(
        AuditLog(
            request_id=req_id,
            key_value=vk.key_masked or vk.key_value,
            logical_model=f"mcp:{server.name}",
            provider_name=f"MCP/{server.title or server.name}",
            status_code=status_code,
            tags=tags_raw[:255],
            total_ms=elapsed_ms,
            department=vk.department or "",
            caller_user=caller_user,
            caller_trace_id=caller_trace_id,
            cost_tags=cost_tags_str,
            prompt_preview=preview_raw[:240],
        )
    )
    await db.commit()
    if empty_ack:
        return Response(status_code=status_code, headers=out_headers)
    return JSONResponse(status_code=status_code, content=resp_body, headers=out_headers)
