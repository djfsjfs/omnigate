from __future__ import annotations

import csv
from datetime import datetime, timedelta, timezone
import io
import json
from pathlib import Path
import re
import secrets
import time
from typing import Any

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request
from fastapi.responses import Response
from pydantic import BaseModel
from sqlalchemy import delete, desc, func, or_, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.config import settings
from app.core.alerts import alert_dispatcher
from app.core.circuit_breaker import circuit_breakers
from app.core.concurrency import concurrency_limiter
from app.core.plugin_engine import PluginBlockError, PluginContext, plugin_manager
from app.core.plugin_loader import load_external_plugins, resolve_plugins_dir
from app.core.pricing import is_model_in_off_peak, parse_schedule_rules
from app.core.providers import breaker_key_for_api_key, provider_registry
from app.core.rbac import (
    ALL_PERMISSION_CODES,
    PERMISSION_GROUPS,
    build_menu_tree,
    build_user_sidebar_tree,
    expand_permissions,
    serialize_menu_row,
)
from app.core.security import (
    AuthPrincipal,
    create_admin_token,
    decrypt_secret,
    encrypt_secret,
    get_all_menus_and_perm_codes,
    get_current_principal,
    hash_password,
    is_encrypted_secret,
    login_rate_limiter,
    mask_app_key,
    record_admin_audit,
    require_admin_auth,
    require_perm,
    require_super_admin,
    resolve_principal_from_username,
    revoke_admin_token,
    validate_upstream_base_url,
    verify_admin_credentials,
    verify_admin_token,
    verify_password,
)
from app.db.database import get_db
from app.db.models import (
    AdminAuditLog,
    AdminUser,
    AlertWebhook,
    AppModelGrant,
    AuditLog,
    KeyPluginOverride,
    MenuItem,
    PluginConfig,
    PromptTemplate,
    Provider,
    ProviderApiKey,
    ProviderModel,
    Role,
    VirtualKey,
)
from app.plugins import rate_limit_plugin, response_cache_plugin, semantic_cache_plugin
from app.plugins.auth_quota import maybe_reset_periodic_budget
from app.schemas.api_schemas import (
    AppGrantsUpdateRequest,
    BatchModelImportRequest,
    LogCleanupRequest,
    ModelCreateRequest,
    ModelUpdateRequest,
    PluginDryRunRequest,
    PluginOverrideRequest,
    PluginUpdateRequest,
    ProviderApiKeyInput,
    ProviderApiKeyUpdateRequest,
    ProviderCreateRequest,
    ProviderUpdateRequest,
    VirtualKeyCreateRequest,
    VirtualKeyUpdateRequest,
)

auth_router = APIRouter(prefix="/api/auth", tags=["auth"])
router = APIRouter(prefix="/api", tags=["admin"], dependencies=[Depends(require_admin_auth)])


class AdminLoginRequest(BaseModel):
    username: str
    password: str


class ChangePasswordRequest(BaseModel):
    old_password: str
    new_password: str


@auth_router.get("/status")
async def auth_status(
    authorization: str | None = Header(default=None),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    if not settings.omnigate_admin_auth_enabled:
        menu_rows, extra_codes = await get_all_menus_and_perm_codes(db)
        all_perms = expand_permissions(["*"], extra_codes)
        return {
            "auth_enabled": False,
            "authenticated": True,
            "user": settings.omnigate_admin_user,
            "display_name": settings.omnigate_admin_user,
            "role": "super_admin",
            "role_name": "超级管理员",
            "data_scope": "all",
            "permissions": all_perms,
            "allowed_app_ids": [],
            "menus": build_user_sidebar_tree(menu_rows, all_perms, is_super_admin=True),
            "is_super_admin": True,
            "is_env_root": True,
        }
    if authorization and authorization.lower().startswith("bearer "):
        try:
            payload = verify_admin_token(authorization[7:].strip())
            uname = str(payload.get("sub") or "")
            p = await resolve_principal_from_username(
                uname,
                str(payload.get("role") or "super_admin"),
                db,
                is_env_root=(uname == settings.omnigate_admin_user),
            )
            return {"auth_enabled": True, "authenticated": True, **p.to_dict()}
        except HTTPException:
            pass
    return {"auth_enabled": True, "authenticated": False, "user": None, "role": None, "permissions": []}


@auth_router.post("/login")
async def admin_login(
    body: AdminLoginRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    client_ip = request.client.host if request.client else "unknown"
    uname = body.username.strip()
    rate_key = f"{client_ip}:{uname.lower()}"
    allowed, retry_after = login_rate_limiter.check_allowed(rate_key)
    if not allowed:
        raise HTTPException(
            status_code=429,
            detail=f"登录失败次数过多，请在 {retry_after} 秒后重试",
            headers={"Retry-After": str(retry_after)},
        )

    role: str | None = None
    is_env_root = False
    db_user = (await db.execute(select(AdminUser).where(AdminUser.username == uname))).scalar_one_or_none()
    if db_user is not None:
        if not db_user.active:
            raise HTTPException(status_code=403, detail="该账号已被停用，请联系超级管理员")
        if verify_password(body.password, db_user.password_hash):
            role = db_user.role
            db_user.last_login_at = datetime.now(timezone.utc)
            await db.commit()
    elif verify_admin_credentials(uname, body.password):
        role = "super_admin"
        is_env_root = True

    if role is None:
        login_rate_limiter.record_failure(rate_key)
        raise HTTPException(status_code=401, detail="用户名或密码错误")

    login_rate_limiter.clear(rate_key)
    principal = await resolve_principal_from_username(uname, role, db, is_env_root=is_env_root)
    token, expires_in = create_admin_token(uname, role=principal.role_code)
    await record_admin_audit(
        db,
        principal,
        action="auth.login",
        resource_type="auth",
        resource_name=uname,
        detail=f"角色 {principal.role_name} 登录控制台",
        request=request,
    )
    return {
        "access_token": token,
        "token_type": "bearer",
        "expires_in": expires_in,
        **principal.to_dict(),
    }


@auth_router.get("/me")
async def admin_me(principal: AuthPrincipal = Depends(get_current_principal)) -> dict[str, Any]:
    return principal.to_dict()


@auth_router.post("/logout")
async def admin_logout(
    request: Request,
    authorization: str | None = Header(default=None),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    revoked = False
    actor = "anonymous"
    role = ""
    if authorization and authorization.lower().startswith("bearer "):
        token = authorization[7:].strip()
        try:
            payload = verify_admin_token(token)
            actor = str(payload.get("sub") or "admin")
            role = str(payload.get("role") or "")
        except HTTPException:
            pass
        revoked = revoke_admin_token(token)
    if revoked:
        await record_admin_audit(
            db,
            AuthPrincipal(user_id=None, username=actor, display_name=actor, role_code=role, role_name=role, data_scope="all"),
            action="auth.logout",
            resource_type="auth",
            resource_name=actor,
            detail="主动退出并吊销当前 JWT 会话",
            request=request,
        )
    return {"ok": True, "revoked": revoked}


@auth_router.post("/change-password")
async def change_own_password(
    body: ChangePasswordRequest,
    request: Request,
    principal: AuthPrincipal = Depends(get_current_principal),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    if len(body.new_password) < 6:
        raise HTTPException(status_code=400, detail="新密码长度不能少于 6 位")
    if principal.is_env_root:
        raise HTTPException(status_code=400, detail="环境变量根超管密码请通过 OMNIGATE_ADMIN_PASSWORD 修改，或创建独立超管成员账号")
    u = await db.get(AdminUser, principal.user_id)
    if u is None:
        raise HTTPException(status_code=404, detail="当前用户不存在")
    if not verify_password(body.old_password, u.password_hash):
        raise HTTPException(status_code=400, detail="原密码不正确")
    u.password_hash = hash_password(body.new_password)
    await db.commit()
    await record_admin_audit(
        db,
        principal,
        action="auth.change_password",
        resource_type="user",
        resource_name=u.username,
        detail="用户自助修改登录密码",
        request=request,
    )
    return {"ok": True}


# ==================== PLUGINS ====================


@router.get("/plugins", dependencies=[Depends(require_perm("plugins:read"))])
async def list_plugins(
    scope: str = Query(default="global"),
    db: AsyncSession = Depends(get_db),
) -> list[dict[str, Any]]:
    await plugin_manager.sync_from_db(db)
    key_scope: str | None = None
    if scope != "global":
        if scope.startswith("app:"):
            try:
                app_id = int(scope.split(":", 1)[1])
            except ValueError:
                app_id = -1
            vk = await db.get(VirtualKey, app_id)
            key_scope = vk.key_value if vk else "__unknown__"
        else:
            key_scope = scope
    resolved = plugin_manager.resolve_all(key_scope)
    return [
        {
            "name": item.plugin.name,
            "title": item.plugin.title,
            "file_path": item.plugin.file_path,
            "description": item.plugin.description,
            "phase": item.plugin.phase,
            "hooks": item.plugin.hooks,
            "priority": item.priority,
            "fail_mode": item.fail_mode,
            "enabled": item.enabled,
            "overridden": item.overridden,
            "config": item.config,
            "config_schema": item.plugin.config_schema,
            "default_error_code": item.plugin.default_error_code,
            "default_error_message": item.plugin.default_error_message,
            "is_external": plugin_manager.is_external(item.plugin.name),
        }
        for item in resolved
    ]


@router.patch("/plugins/{plugin_name}", dependencies=[Depends(require_perm("plugins:write"))])
async def update_plugin(
    plugin_name: str,
    body: PluginUpdateRequest,
    request: Request,
    principal: AuthPrincipal = Depends(get_current_principal),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    row = await db.get(PluginConfig, plugin_name)
    if row is None:
        raise HTTPException(status_code=404, detail=f"插件不存在: {plugin_name}")

    if body.enabled is not None:
        row.enabled = body.enabled
    if body.priority is not None:
        row.priority = body.priority
    if body.fail_mode in {"closed", "open"}:
        row.fail_mode = body.fail_mode
    if body.config is not None:
        row.config_json = json.dumps(body.config, ensure_ascii=False)

    await db.commit()
    await plugin_manager.sync_from_db(db)
    await record_admin_audit(
        db,
        principal,
        action="plugin.update",
        resource_type="plugin",
        resource_name=plugin_name,
        detail=f"enabled={row.enabled}, priority={row.priority}",
        request=request,
    )
    return {"ok": True, "name": plugin_name}


@router.put("/plugins/{plugin_name}/override", dependencies=[Depends(require_perm("plugins:write"))])
async def set_plugin_override(
    plugin_name: str,
    body: PluginOverrideRequest,
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    target_key_val = body.key_value
    if body.app_id is not None:
        vk = await db.get(VirtualKey, body.app_id)
        if vk is None:
            raise HTTPException(status_code=404, detail="应用不存在")
        target_key_val = vk.key_value
    if not target_key_val:
        raise HTTPException(status_code=400, detail="缺少应用标识")
    result = await db.execute(
        select(KeyPluginOverride).where(
            KeyPluginOverride.key_value == target_key_val,
            KeyPluginOverride.plugin_name == plugin_name,
        )
    )
    existing = result.scalar_one_or_none()
    if body.enabled is None:
        if existing is not None:
            await db.delete(existing)
    else:
        if existing is None:
            db.add(
                KeyPluginOverride(
                    key_value=target_key_val,
                    plugin_name=plugin_name,
                    enabled=body.enabled,
                )
            )
        else:
            existing.enabled = body.enabled

    await db.commit()
    await plugin_manager.sync_from_db(db)
    return {"ok": True, "plugin_name": plugin_name, "key_value": body.key_value, "enabled": body.enabled}


@router.post("/plugins/cache/clear", dependencies=[Depends(require_perm("plugins:write"))])
async def clear_response_cache() -> dict[str, Any]:
    await response_cache_plugin.clear_async()
    semantic_cache_plugin.clear()
    return {"ok": True}


@router.post("/plugins/reload", dependencies=[Depends(require_perm("plugins:write"))])
async def reload_external_plugins(db: AsyncSession = Depends(get_db)) -> dict[str, Any]:
    result = load_external_plugins()
    await plugin_manager.sync_from_db(db)
    return {"ok": True, **result}


@router.post("/plugins/dry-run")
async def dry_run_plugins(
    body: PluginDryRunRequest,
    principal: AuthPrincipal = Depends(require_perm("plugins:read")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """零成本策略管线仿真演练：仅执行前置策略链，不扣减预算/限流，不请求上游模型。"""
    await plugin_manager.sync_from_db(db)
    key_val = ""
    vk: VirtualKey | None = None
    if body.app_id is not None:
        vk = await _load_key_full(db, body.app_id)
        if not principal.can_access_app(vk):
            raise HTTPException(status_code=403, detail="权限不足：当前数据范围无法使用该应用进行仿真")
        key_val = vk.key_value

    messages = (
        [m.model_dump(exclude_none=True) for m in body.messages]
        if body.messages
        else [{"role": "user", "content": body.prompt or "请测试策略管线"}]
    )
    ctx = PluginContext(
        api_key=key_val or "dry-run-preview",
        logical_model=body.model.strip() or "chat-smart",
        messages=messages,
        db=db,
        key_record=vk,
    )
    skip_mutating = {"auth_quota", "rate_limit", "response_cache", "semantic_cache"}
    active_pre = plugin_manager.resolve_active(key_val or None, phase="pre")
    original_model = ctx.logical_model
    blocked = False
    status_code = 200
    error_code = ""
    error_message = ""

    for item in active_pre:
        if item.plugin.name in skip_mutating:
            continue
        t0 = time.monotonic()
        try:
            detail = await item.plugin.before_request(ctx, item.config)
            dur = max(0, int((time.monotonic() - t0) * 1000))
            if detail:
                ctx.add_trace(item.plugin.name, "pre", item.priority, "ok", detail, dur)
        except PluginBlockError as exc:
            dur = max(0, int((time.monotonic() - t0) * 1000))
            custom_code = str(item.config.get("custom_error_code") or "").strip()
            custom_msg = str(item.config.get("custom_error_message") or "").strip()
            blocked = True
            status_code = exc.status_code
            error_code = custom_code or exc.error_code
            error_message = custom_msg or exc.message
            ctx.add_trace(item.plugin.name, "pre", item.priority, "error", f"拦截({status_code}): {error_message}", dur)
            ctx.tags.add("blocked")
            break
        except Exception as exc:
            dur = max(0, int((time.monotonic() - t0) * 1000))
            if item.fail_mode == "closed":
                blocked = True
                status_code = 500
                error_code = "plugin_runtime_error"
                error_message = str(exc)
                ctx.add_trace(item.plugin.name, "pre", item.priority, "error", f"异常阻断: {exc}", dur)
                break
            ctx.add_trace(item.plugin.name, "pre", item.priority, "warn", f"异常放行: {exc}", dur)

    routed_target = ""
    if ctx.route_candidates:
        first_c = ctx.route_candidates[0]
        routed_target = f"{first_c.provider.name} [{first_c.key_label}] → {first_c.provider_model.upstream_model}"

    pii_diff = None
    if ctx.pii_map:
        pii_diff = {
            "masked_items": [{"placeholder": k, "original": v} for k, v in ctx.pii_map.items()],
        }

    return {
        "blocked": blocked,
        "status_code": status_code,
        "error_code": error_code,
        "error_message": error_message,
        "original_model": original_model,
        "routed_model": ctx.logical_model,
        "routed_target": routed_target,
        "candidate_count": len(ctx.route_candidates),
        "pii_diff": pii_diff,
        "final_messages": ctx.messages,
        "tags": sorted(ctx.tags),
        "plugin_trace": [t.__dict__ for t in ctx.plugin_trace],
    }


# ==================== PROVIDERS + MULTI-KEY (FAILOVER ONLY) ====================


def _mask_secret(raw: str) -> str:
    s = (raw or "").strip()
    if not s:
        return ""
    if len(s) <= 10:
        return "****"
    return s[:6] + "****" + s[-4:]


def _provider_to_dict(p: Provider) -> dict[str, Any]:
    adapter = provider_registry.get(p.adapter_type)
    try:
        extra_headers = json.loads(p.extra_headers_json or "{}")
    except json.JSONDecodeError:
        extra_headers = {}

    keys_list = []
    ready_key_count = 0
    for k in sorted(p.api_keys or [], key=lambda x: (x.priority, x.id)):
        plain_secret = decrypt_secret(k.api_key)
        has_secret = bool(plain_secret.strip())
        key_ready = k.enabled and adapter.is_key_ready(p, k)
        if key_ready:
            ready_key_count += 1
        bk = breaker_key_for_api_key(p.name, k.label)
        keys_list.append(
            {
                "id": k.id,
                "label": k.label,
                "has_api_key": has_secret,
                "api_key_masked": _mask_secret(plain_secret),
                "encrypted": is_encrypted_secret(k.api_key),
                "priority": k.priority,
                "enabled": k.enabled,
                "ready": key_ready,
                "circuit_state": circuit_breakers.get_status(bk),
                "last_health_status": getattr(k, "last_health_status", None) or "unknown",
                "last_health_latency_ms": int(getattr(k, "last_health_latency_ms", 0) or 0),
                "last_checked_at": k.last_checked_at.isoformat() if getattr(k, "last_checked_at", None) else None,
            }
        )

    provider_ready = (not adapter.preset.requires_api_key) or (ready_key_count > 0)
    return {
        "id": p.id,
        "name": p.name,
        "adapter_type": p.adapter_type,
        "adapter_label": adapter.preset.label,
        "base_url": p.base_url,
        "requires_api_key": adapter.preset.requires_api_key,
        "extra_headers": extra_headers,
        "timeout_sec": p.timeout_sec,
        "description": p.description,
        "enabled": p.enabled,
        "ready": provider_ready,
        "ready_key_count": ready_key_count,
        "model_count": len(p.models or []),
        "avg_ttft_ms": p.avg_ttft_ms,
        "suggested_models": adapter.preset.suggested_models,
        "api_keys": keys_list,
    }


async def _load_provider_full(db: AsyncSession, provider_id: int) -> Provider:
    result = await db.execute(
        select(Provider)
        .options(selectinload(Provider.api_keys), selectinload(Provider.models))
        .where(Provider.id == provider_id)
    )
    p = result.scalar_one_or_none()
    if p is None:
        raise HTTPException(status_code=404, detail="供应商不存在")
    return p


@router.get("/providers/presets", dependencies=[Depends(require_perm("providers:read"))])
async def list_provider_presets() -> list[dict[str, Any]]:
    return provider_registry.list_presets()


@router.get("/providers", dependencies=[Depends(require_perm("providers:read"))])
async def list_providers(db: AsyncSession = Depends(get_db)) -> list[dict[str, Any]]:
    result = await db.execute(
        select(Provider)
        .options(selectinload(Provider.api_keys), selectinload(Provider.models))
        .order_by(desc(Provider.enabled), Provider.id)
    )
    return [_provider_to_dict(p) for p in result.scalars().all()]


@router.post("/providers", dependencies=[Depends(require_perm("providers:write"))])
async def create_provider(
    body: ProviderCreateRequest,
    request: Request,
    principal: AuthPrincipal = Depends(get_current_principal),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    adapter = provider_registry.get(body.adapter_type)
    base_url = validate_upstream_base_url(body.base_url.strip() or adapter.preset.default_base_url, body.adapter_type)

    p = Provider(
        name=body.name.strip(),
        adapter_type=body.adapter_type,
        base_url=base_url,
        extra_headers_json=json.dumps(body.extra_headers, ensure_ascii=False),
        timeout_sec=body.timeout_sec,
        description=body.description.strip() or adapter.preset.description,
        enabled=body.enabled,
    )
    db.add(p)
    try:
        await db.flush()
    except IntegrityError as exc:
        await db.rollback()
        raise HTTPException(status_code=409, detail=f"供应商名称已存在: {body.name}") from exc

    for idx, k_in in enumerate(body.api_keys, start=1):
        if not k_in.label.strip():
            continue
        db.add(
            ProviderApiKey(
                provider_id=p.id,
                label=k_in.label.strip(),
                api_key=encrypt_secret(k_in.api_key),
                priority=k_in.priority or idx,
                enabled=k_in.enabled,
            )
        )

    try:
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise HTTPException(status_code=409, detail="同一供应商下存在重复的 API Key 标签") from exc

    await record_admin_audit(
        db, principal, action="provider.create", resource_type="provider", resource_name=p.name, detail=p.adapter_type, request=request
    )
    return _provider_to_dict(await _load_provider_full(db, p.id))


@router.patch("/providers/{provider_id}", dependencies=[Depends(require_perm("providers:write"))])
async def update_provider(
    provider_id: int,
    body: ProviderUpdateRequest,
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    p = await _load_provider_full(db, provider_id)
    data = body.model_dump(exclude_none=True)
    if "base_url" in data:
        target_adapter = str(data.get("adapter_type") or p.adapter_type)
        data["base_url"] = validate_upstream_base_url(str(data["base_url"]), target_adapter)
    if "extra_headers" in data:
        p.extra_headers_json = json.dumps(data.pop("extra_headers"), ensure_ascii=False)
    for field, val in data.items():
        setattr(p, field, val.strip() if isinstance(val, str) else val)
    try:
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise HTTPException(status_code=409, detail="供应商名称重复") from exc
    return _provider_to_dict(await _load_provider_full(db, provider_id))


@router.delete("/providers/{provider_id}", dependencies=[Depends(require_perm("providers:write"))])
async def delete_provider(
    provider_id: int,
    request: Request,
    principal: AuthPrincipal = Depends(get_current_principal),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    p = await db.get(Provider, provider_id)
    if p is None:
        raise HTTPException(status_code=404, detail="供应商不存在")
    pname = p.name
    await db.delete(p)
    await db.commit()
    await record_admin_audit(
        db, principal, action="provider.delete", resource_type="provider", resource_name=pname, request=request
    )
    return {"ok": True, "deleted_id": provider_id}


@router.post("/providers/health-check", dependencies=[Depends(require_perm("providers:write"))])
async def probe_all_providers_health(
    provider_id: int | None = Query(default=None),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """一键主动巡检上游供应商连通性与延迟，并持久化每个 Key 的最近探测状态。"""
    stmt = (
        select(Provider)
        .options(selectinload(Provider.api_keys), selectinload(Provider.models))
        .where(Provider.enabled.is_(True))
        .order_by(Provider.id)
    )
    if provider_id is not None:
        stmt = stmt.where(Provider.id == provider_id)
    providers = list((await db.execute(stmt)).scalars().all())
    now = datetime.now(timezone.utc)
    results: list[dict[str, Any]] = []
    healthy_count = 0

    for p in providers:
        adapter = provider_registry.get(p.adapter_type)
        ready_keys = [k for k in sorted(p.api_keys or [], key=lambda x: (x.priority, x.id)) if k.enabled and adapter.is_key_ready(p, k)]
        if adapter.preset.requires_api_key and not ready_keys:
            results.append(
                {
                    "provider_id": p.id,
                    "provider_name": p.name,
                    "key_label": "-",
                    "ok": False,
                    "latency_ms": 0,
                    "detail": "未配置有效 API Key，跳过探测",
                }
            )
            continue
        target_key = ready_keys[0] if ready_keys else None
        t0 = time.monotonic()
        ok, detail, models = await adapter.probe_and_fetch_models(p, target_key)
        latency_ms = max(1, int((time.monotonic() - t0) * 1000))
        p.avg_ttft_ms = latency_ms
        if target_key is not None:
            target_key.last_health_status = "ok" if ok else "error"
            target_key.last_health_latency_ms = latency_ms
            target_key.last_checked_at = now
        if ok:
            healthy_count += 1
        results.append(
            {
                "provider_id": p.id,
                "provider_name": p.name,
                "key_label": target_key.label if target_key else "免Key",
                "ok": ok,
                "latency_ms": latency_ms,
                "model_count": len(models),
                "detail": detail,
                "checked_at": now.isoformat(),
            }
        )

    await db.commit()
    return {
        "checked_count": len(results),
        "healthy_count": healthy_count,
        "checked_at": now.isoformat(),
        "results": results,
    }


@router.post("/providers/{provider_id}/test", dependencies=[Depends(require_perm("providers:write"))])
async def test_provider_connection(
    provider_id: int,
    key_id: int | None = Query(default=None),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    p = await _load_provider_full(db, provider_id)
    key_rec = next((k for k in p.api_keys if k.id == key_id), None) if key_id else (p.api_keys[0] if p.api_keys else None)
    t0 = time.monotonic()
    adapter = provider_registry.get(p.adapter_type)
    ok, detail, models = await adapter.probe_and_fetch_models(p, key_rec)
    latency_ms = max(1, int((time.monotonic() - t0) * 1000))
    p.avg_ttft_ms = latency_ms
    if key_rec is not None:
        key_rec.last_health_status = "ok" if ok else "error"
        key_rec.last_health_latency_ms = latency_ms
        key_rec.last_checked_at = datetime.now(timezone.utc)
    await db.commit()
    return {
        "ok": ok,
        "latency_ms": latency_ms,
        "detail": detail,
        "models": models,
        "provider": _provider_to_dict(await _load_provider_full(db, provider_id)),
    }


@router.post("/providers/{provider_id}/keys", dependencies=[Depends(require_perm("providers:write"))])
async def add_provider_key(
    provider_id: int,
    body: ProviderApiKeyInput,
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    await _load_provider_full(db, provider_id)
    k = ProviderApiKey(
        provider_id=provider_id,
        label=body.label.strip(),
        api_key=encrypt_secret(body.api_key),
        priority=body.priority,
        enabled=body.enabled,
    )
    db.add(k)
    try:
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise HTTPException(status_code=409, detail=f"该供应商下已存在同名 Key: {body.label}") from exc
    return _provider_to_dict(await _load_provider_full(db, provider_id))


@router.patch("/providers/{provider_id}/keys/{key_id}", dependencies=[Depends(require_perm("providers:write"))])
async def update_provider_key(
    provider_id: int,
    key_id: int,
    body: ProviderApiKeyUpdateRequest,
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    k = await db.get(ProviderApiKey, key_id)
    if k is None or k.provider_id != provider_id:
        raise HTTPException(status_code=404, detail="API Key 不存在")
    for field, val in body.model_dump(exclude_none=True).items():
        if field == "api_key":
            k.api_key = encrypt_secret(str(val))
        else:
            setattr(k, field, val.strip() if isinstance(val, str) else val)
    try:
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise HTTPException(status_code=409, detail="Key 标签名重复") from exc
    return _provider_to_dict(await _load_provider_full(db, provider_id))


@router.delete("/providers/{provider_id}/keys/{key_id}", dependencies=[Depends(require_perm("providers:write"))])
async def delete_provider_key(
    provider_id: int,
    key_id: int,
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    k = await db.get(ProviderApiKey, key_id)
    if k is None or k.provider_id != provider_id:
        raise HTTPException(status_code=404, detail="API Key 不存在")
    await db.delete(k)
    await db.commit()
    return _provider_to_dict(await _load_provider_full(db, provider_id))


@router.post("/providers/{provider_id}/keys/{key_id}/circuit", dependencies=[Depends(require_perm("providers:write"))])
async def toggle_provider_key_circuit(
    provider_id: int,
    key_id: int,
    action: str = Query(pattern="^(open|close)$"),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    p = await _load_provider_full(db, provider_id)
    k = next((x for x in p.api_keys if x.id == key_id), None)
    if k is None:
        raise HTTPException(status_code=404, detail="API Key 不存在")
    bk = breaker_key_for_api_key(p.name, k.label)
    if action == "open":
        circuit_breakers.force_open(bk)
    else:
        circuit_breakers.force_close(bk)
    return _provider_to_dict(p)


# ==================== STANDALONE MODEL MANAGEMENT (/api/models) ====================


def _model_to_dict(m: ProviderModel) -> dict[str, Any]:
    p = m.provider
    adapter = provider_registry.get(p.adapter_type)
    ready_keys = [k for k in (p.api_keys or []) if k.enabled and adapter.is_key_ready(p, k)]
    bound_k = m.bound_key
    bound_ready = bool(bound_k and bound_k.enabled and adapter.is_key_ready(p, bound_k)) if bound_k else False
    backup_count = len([k for k in ready_keys if not bound_k or k.id != bound_k.id])

    if not m.enabled:
        run_status = "模型停用"
        routable = False
    elif not p.enabled:
        run_status = "供应商停用"
        routable = False
    elif m.stop_on_free_exhausted and m.free_quota_tokens > 0 and m.used_free_tokens >= m.free_quota_tokens:
        run_status = "免费额度耗尽"
        routable = False
    elif not adapter.preset.requires_api_key and not p.api_keys:
        run_status = "可调用(免Key)"
        routable = True
    elif bound_k and bound_ready:
        run_status = "就绪"
        routable = True
    elif m.fallback_to_backup_keys and len(ready_keys) > 0:
        run_status = "主Key未就绪(可兜底)"
        routable = True
    else:
        run_status = "缺少有效Key"
        routable = False

    try:
        caps = json.loads(m.capabilities_json or "[]")
    except json.JSONDecodeError:
        caps = []

    off_peak_rules = parse_schedule_rules(m.off_peak_rules_json)
    if not off_peak_rules and m.off_peak_enabled:
        off_peak_rules = [{"days": [1, 2, 3, 4, 5, 6, 7], "start": m.off_peak_start, "end": m.off_peak_end}]

    return {
        "id": m.id,
        "provider_id": m.provider_id,
        "provider_name": p.name,
        "provider_enabled": p.enabled,
        "adapter_type": p.adapter_type,
        "model_name": m.model_name,
        "upstream_model": m.upstream_model,
        "bound_key_id": m.bound_key_id,
        "bound_key_label": bound_k.label if bound_k else None,
        "bound_key_ready": bound_ready,
        "fallback_to_backup_keys": m.fallback_to_backup_keys,
        "backup_key_count": backup_count,
        "priority": m.priority,
        "traffic_weight": int(getattr(m, "traffic_weight", 0) or 0),
        "price_in_per_1m": m.price_in_per_1m,
        "price_out_per_1m": m.price_out_per_1m,
        "price_cache_hit_per_1m": m.price_cache_hit_per_1m,
        "price_cache_write_per_1m": m.price_cache_write_per_1m,
        "discount_rate": m.discount_rate,
        "off_peak_enabled": m.off_peak_enabled,
        "off_peak_mode": m.off_peak_mode or "peak",
        "off_peak_rules": off_peak_rules,
        "off_peak_start": m.off_peak_start,
        "off_peak_end": m.off_peak_end,
        "off_peak_discount": m.off_peak_discount,
        "currently_off_peak": is_model_in_off_peak(m),
        "free_quota_tokens": m.free_quota_tokens,
        "used_free_tokens": m.used_free_tokens,
        "stop_on_free_exhausted": m.stop_on_free_exhausted,
        "context_length": m.context_length,
        "max_input_tokens": m.max_input_tokens,
        "max_output_tokens": m.max_output_tokens,
        "input_modalities": [x.strip() for x in (m.input_modalities or "text").split(",") if x.strip()],
        "output_modalities": [x.strip() for x in (m.output_modalities or "text").split(",") if x.strip()],
        "capabilities": caps if isinstance(caps, list) else [],
        "enabled": m.enabled,
        "routable": routable,
        "run_status": run_status,
    }


@router.get("/models", dependencies=[Depends(require_perm("models:read"))])
async def list_managed_models(
    provider_id: int | None = Query(default=None),
    db: AsyncSession = Depends(get_db),
) -> list[dict[str, Any]]:
    stmt = (
        select(ProviderModel)
        .options(
            selectinload(ProviderModel.provider).selectinload(Provider.api_keys),
            selectinload(ProviderModel.bound_key),
        )
        .order_by(ProviderModel.model_name, ProviderModel.priority, ProviderModel.id)
    )
    if provider_id is not None:
        stmt = stmt.where(ProviderModel.provider_id == provider_id)
    result = await db.execute(stmt)
    return [_model_to_dict(m) for m in result.scalars().all()]


@router.post("/models", dependencies=[Depends(require_perm("models:write"))])
async def create_managed_model(
    body: ModelCreateRequest,
    request: Request,
    principal: AuthPrincipal = Depends(get_current_principal),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    p = await _load_provider_full(db, body.provider_id)
    if body.bound_key_id is not None and not any(k.id == body.bound_key_id for k in p.api_keys):
        raise HTTPException(status_code=400, detail="所绑定的 API Key 不属于该供应商")

    m = ProviderModel(
        provider_id=body.provider_id,
        model_name=body.model_name.strip(),
        upstream_model=(body.upstream_model or body.model_name).strip(),
        bound_key_id=body.bound_key_id,
        fallback_to_backup_keys=body.fallback_to_backup_keys,
        priority=body.priority,
        traffic_weight=body.traffic_weight,
        price_in_per_1m=body.price_in_per_1m,
        price_out_per_1m=body.price_out_per_1m,
        price_cache_hit_per_1m=body.price_cache_hit_per_1m,
        price_cache_write_per_1m=body.price_cache_write_per_1m,
        discount_rate=body.discount_rate,
        off_peak_enabled=body.off_peak_enabled,
        off_peak_mode=body.off_peak_mode,
        off_peak_rules_json=json.dumps([r.model_dump() for r in body.off_peak_rules], ensure_ascii=False),
        off_peak_start=body.off_peak_rules[0].start if body.off_peak_rules else body.off_peak_start,
        off_peak_end=body.off_peak_rules[0].end if body.off_peak_rules else body.off_peak_end,
        off_peak_discount=body.off_peak_discount,
        free_quota_tokens=body.free_quota_tokens,
        stop_on_free_exhausted=body.stop_on_free_exhausted,
        context_length=body.context_length,
        max_input_tokens=body.max_input_tokens,
        max_output_tokens=body.max_output_tokens,
        input_modalities=",".join(body.input_modalities),
        output_modalities=",".join(body.output_modalities),
        capabilities_json=json.dumps(body.capabilities, ensure_ascii=False),
        enabled=body.enabled,
    )
    db.add(m)
    try:
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise HTTPException(status_code=409, detail=f"该供应商下已存在同名模型: {body.model_name}") from exc

    await record_admin_audit(
        db, principal, action="model.create", resource_type="model", resource_name=m.model_name, detail=f"provider_id={m.provider_id}", request=request
    )
    result = await db.execute(
        select(ProviderModel)
        .options(
            selectinload(ProviderModel.provider).selectinload(Provider.api_keys),
            selectinload(ProviderModel.bound_key),
        )
        .where(ProviderModel.id == m.id)
    )
    return _model_to_dict(result.scalar_one())


@router.patch("/models/{model_id}", dependencies=[Depends(require_perm("models:write"))])
async def update_managed_model(
    model_id: int,
    body: ModelUpdateRequest,
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    m = await db.get(ProviderModel, model_id)
    if m is None:
        raise HTTPException(status_code=404, detail="模型不存在")

    target_provider_id = body.provider_id if body.provider_id is not None else m.provider_id
    p = await _load_provider_full(db, target_provider_id)

    data = body.model_dump(exclude_none=True)
    clear_bound = data.pop("clear_bound_key", False)
    if clear_bound:
        m.bound_key_id = None
    elif "bound_key_id" in data:
        if not any(k.id == data["bound_key_id"] for k in p.api_keys):
            raise HTTPException(status_code=400, detail="所绑定的 API Key 不属于目标供应商")
    elif body.provider_id is not None and body.provider_id != m.provider_id:
        # Provider changed without specifying new bound key -> reset bound key
        m.bound_key_id = None

    if "off_peak_rules" in data:
        rules_list = data.pop("off_peak_rules")
        m.off_peak_rules_json = json.dumps(rules_list, ensure_ascii=False)
        if rules_list:
            m.off_peak_start = rules_list[0].get("start", m.off_peak_start)
            m.off_peak_end = rules_list[0].get("end", m.off_peak_end)
    if "input_modalities" in data:
        m.input_modalities = ",".join(data.pop("input_modalities"))
    if "output_modalities" in data:
        m.output_modalities = ",".join(data.pop("output_modalities"))
    if "capabilities" in data:
        m.capabilities_json = json.dumps(data.pop("capabilities"), ensure_ascii=False)

    for field, val in data.items():
        setattr(m, field, val.strip() if isinstance(val, str) else val)

    try:
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise HTTPException(status_code=409, detail="同一供应商下模型名称重复") from exc

    result = await db.execute(
        select(ProviderModel)
        .options(
            selectinload(ProviderModel.provider).selectinload(Provider.api_keys),
            selectinload(ProviderModel.bound_key),
        )
        .where(ProviderModel.id == model_id)
    )
    return _model_to_dict(result.scalar_one())


@router.post("/models/batch")
async def batch_import_models(
    body: BatchModelImportRequest,
    request: Request,
    principal: AuthPrincipal = Depends(require_perm("models:write")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    p = await _load_provider_full(db, body.provider_id)
    if body.bound_key_id is not None and not any(k.id == body.bound_key_id for k in p.api_keys):
        raise HTTPException(status_code=400, detail="所绑定的 API Key 不属于该供应商")
    existing_names = {
        m.model_name
        for m in (
            await db.execute(select(ProviderModel).where(ProviderModel.provider_id == body.provider_id))
        ).scalars().all()
    }
    created_names: list[str] = []
    skipped_names: list[str] = []
    for item in body.models:
        mname = item.model_name.strip()
        if not mname:
            continue
        if mname in existing_names or mname in created_names:
            skipped_names.append(mname)
            continue
        db.add(
            ProviderModel(
                provider_id=body.provider_id,
                model_name=mname,
                upstream_model=(item.upstream_model or mname).strip(),
                bound_key_id=body.bound_key_id,
                fallback_to_backup_keys=body.fallback_to_backup_keys,
                priority=1,
                price_in_per_1m=item.price_in_per_1m,
                price_out_per_1m=item.price_out_per_1m,
                price_cache_hit_per_1m=item.price_cache_hit_per_1m,
                context_length=item.context_length,
                max_input_tokens=item.context_length,
                max_output_tokens=item.max_output_tokens,
                enabled=True,
            )
        )
        created_names.append(mname)

    await db.commit()
    if created_names:
        await record_admin_audit(
            db,
            principal,
            action="model.batch_create",
            resource_type="model",
            resource_name=p.name,
            detail=f"批量导入 {len(created_names)} 个模型（跳过 {len(skipped_names)} 个重复）",
            request=request,
        )
    return {"ok": True, "created": created_names, "skipped": skipped_names}


@router.delete("/models/{model_id}", dependencies=[Depends(require_perm("models:write"))])
async def delete_managed_model(
    model_id: int,
    request: Request,
    principal: AuthPrincipal = Depends(get_current_principal),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    m = await db.get(ProviderModel, model_id)
    if m is None:
        raise HTTPException(status_code=404, detail="模型不存在")
    mname = m.model_name
    await db.delete(m)
    await db.commit()
    await record_admin_audit(
        db, principal, action="model.delete", resource_type="model", resource_name=mname, request=request
    )
    return {"ok": True, "deleted_id": model_id}


@router.get("/models-summary")
async def list_models_summary(db: AsyncSession = Depends(get_db)) -> list[dict[str, Any]]:
    result = await db.execute(
        select(ProviderModel)
        .join(Provider, ProviderModel.provider_id == Provider.id)
        .options(
            selectinload(ProviderModel.provider).selectinload(Provider.api_keys),
            selectinload(ProviderModel.bound_key),
        )
        .where(ProviderModel.enabled.is_(True), Provider.enabled.is_(True))
        .order_by(ProviderModel.model_name, ProviderModel.priority)
    )
    summary: dict[str, dict[str, Any]] = {}
    for pm in result.scalars().all():
        info = _model_to_dict(pm)
        item = summary.setdefault(
            pm.model_name,
            {"model": pm.model_name, "ready_providers": 0, "targets": []},
        )
        if info["routable"]:
            item["ready_providers"] += 1
            key_hint = info["bound_key_label"] or "首选Key"
            item["targets"].append(f"{pm.provider.name}[{key_hint}]")
    sr_resolved = next((r for r in plugin_manager.resolve_active(None, phase="pre") if r.plugin.name == "smart_router"), None)
    if sr_resolved is not None:
        trig = str(sr_resolved.config.get("trigger_model") or "auto-route").strip()
        s_mod = str(sr_resolved.config.get("simple_model") or "chat-fast").strip()
        c_mod = str(sr_resolved.config.get("complex_model") or "chat-smart").strip()
        if trig and trig not in summary:
            summary[trig] = {
                "model": trig,
                "ready_providers": 1,
                "targets": [f"智能分流({s_mod}/{c_mod})"],
            }
    return sorted(summary.values(), key=lambda x: (-x["ready_providers"], x["model"]))


# ==================== APPLICATIONS (APP KEYS) ====================


def _mask_app_key(raw: str) -> str:
    s = (raw or "").strip()
    if not s:
        return ""
    if len(s) <= 12:
        return s[:4] + "••••" + s[-2:]
    return s[:8] + "••••" + s[-4:]


def _key_to_dict(k: VirtualKey, *, include_plain: bool = False) -> dict[str, Any]:
    cur_rpm, cur_tpm = rate_limit_plugin.get_usage(k.key_value)
    grants = []
    for g in (k.model_grants or []):
        m_rpm, m_tpm = rate_limit_plugin.get_model_usage(k.key_value, g.model_name)
        grants.append(
            {
                "id": g.id,
                "model_name": g.model_name,
                "enabled": g.enabled,
                "rpm_limit_override": g.rpm_limit_override,
                "tpm_limit_override": g.tpm_limit_override,
                "current_rpm": m_rpm,
                "current_tpm": m_tpm,
            }
        )
    enabled_grants = [g for g in grants if g["enabled"]]
    override_count = sum(
        1
        for g in enabled_grants
        if (g["rpm_limit_override"] is not None and g["rpm_limit_override"] > 0)
        or (g["tpm_limit_override"] is not None and g["tpm_limit_override"] > 0)
    )
    data: dict[str, Any] = {
        "id": k.id,
        "key_masked": _mask_app_key(k.key_value),
        "name": k.name,
        "allowed_models": k.allowed_models,
        "model_access_mode": k.model_access_mode or "all",
        "model_grants": grants,
        "granted_model_count": len(enabled_grants),
        "override_limit_count": override_count,
        "rpm_limit": k.rpm_limit,
        "tpm_limit": k.tpm_limit,
        "current_rpm": cur_rpm,
        "current_tpm": cur_tpm,
        "budget_cny": k.budget_cny,
        "used_cny": round(k.used_cny, 6),
        "budget_period": getattr(k, "budget_period", None) or "total",
        "budget_reset_at": k.budget_reset_at.isoformat() if getattr(k, "budget_reset_at", None) else None,
        "department": getattr(k, "department", None) or "默认部门",
        "owner_email": getattr(k, "owner_email", None) or "",
        "max_concurrency": int(getattr(k, "max_concurrency", 0) or 0),
        "current_concurrency": concurrency_limiter.get_active(k.id),
        "expires_at": k.expires_at.isoformat() if getattr(k, "expires_at", None) else None,
        "ip_whitelist": getattr(k, "ip_whitelist", None) or "",
        "active": k.active,
        "owner_user_id": k.owner_user_id,
        "created_at": k.created_at.isoformat() if k.created_at else None,
    }
    if include_plain:
        data["plain_key"] = k.key_value
        data["key_value"] = k.key_value
    return data


async def _load_key_full(db: AsyncSession, key_id: int) -> VirtualKey:
    result = await db.execute(
        select(VirtualKey)
        .options(selectinload(VirtualKey.model_grants))
        .where(VirtualKey.id == key_id)
        .execution_options(populate_existing=True)
    )
    k = result.scalar_one_or_none()
    if k is None:
        raise HTTPException(status_code=404, detail="应用不存在")
    return k


@router.get("/keys")
async def list_keys(
    principal: AuthPrincipal = Depends(require_perm("apps:read")),
    db: AsyncSession = Depends(get_db),
) -> list[dict[str, Any]]:
    result = await db.execute(
        select(VirtualKey)
        .options(selectinload(VirtualKey.model_grants))
        .order_by(desc(VirtualKey.id))
    )
    all_keys = list(result.scalars().all())
    any_reset = False
    for k in all_keys:
        if maybe_reset_periodic_budget(k):
            any_reset = True
    if any_reset:
        await db.commit()
    items = [k for k in all_keys if principal.can_access_app(k)]
    return [_key_to_dict(k, include_plain=False) for k in items]


def _parse_optional_iso_dt(raw: str | None) -> datetime | None:
    if not raw or not raw.strip():
        return None
    s = raw.strip().replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(s)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=f"无效的时间格式（需 ISO-8601）：{raw}") from exc
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


@router.post("/keys")
async def create_key(
    body: VirtualKeyCreateRequest,
    request: Request,
    principal: AuthPrincipal = Depends(require_perm("apps:write")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    key_val = f"sk-omni-{secrets.token_hex(6)}"
    k = VirtualKey(
        key_value=key_val,
        name=body.name,
        allowed_models=body.allowed_models,
        model_access_mode=body.model_access_mode,
        rpm_limit=body.rpm_limit,
        tpm_limit=body.tpm_limit,
        budget_cny=body.budget_cny,
        used_cny=0.0,
        budget_period=body.budget_period,
        budget_reset_at=datetime.now(timezone.utc),
        department=(body.department or "默认部门").strip() or "默认部门",
        owner_email=(body.owner_email or "").strip(),
        max_concurrency=body.max_concurrency,
        expires_at=_parse_optional_iso_dt(body.expires_at),
        ip_whitelist=(body.ip_whitelist or "").strip(),
        active=True,
        owner_user_id=principal.user_id,
    )
    db.add(k)
    await db.commit()
    await record_admin_audit(
        db,
        principal,
        action="app.create",
        resource_type="app",
        resource_name=k.name,
        detail=f"dept={k.department}, budget=¥{k.budget_cny} ({k.budget_period}), max_conc={k.max_concurrency}",
        request=request,
    )
    return _key_to_dict(await _load_key_full(db, k.id), include_plain=True)


@router.patch("/keys/{key_id}")
async def update_key(
    key_id: int,
    body: VirtualKeyUpdateRequest,
    request: Request,
    principal: AuthPrincipal = Depends(require_perm("apps:write")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    k = await _load_key_full(db, key_id)
    if not principal.can_access_app(k):
        raise HTTPException(status_code=403, detail="权限不足：当前数据范围仅允许操作自己负责的应用")
    data = body.model_dump(exclude_none=True)
    clear_exp = data.pop("clear_expires_at", False)
    if clear_exp:
        k.expires_at = None
        data.pop("expires_at", None)
    elif "expires_at" in data:
        k.expires_at = _parse_optional_iso_dt(data.pop("expires_at"))
    for field, val in data.items():
        setattr(k, field, val.strip() if isinstance(val, str) else val)
    await db.commit()
    await record_admin_audit(
        db, principal, action="app.update", resource_type="app", resource_name=k.name, request=request
    )
    return _key_to_dict(await _load_key_full(db, key_id), include_plain=False)


@router.put("/keys/{key_id}/grants")
async def update_app_grants(
    key_id: int,
    body: AppGrantsUpdateRequest,
    request: Request,
    principal: AuthPrincipal = Depends(require_perm("apps:grant")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    k = await _load_key_full(db, key_id)
    if not principal.can_access_app(k):
        raise HTTPException(status_code=403, detail="权限不足：当前数据范围仅允许授权自己负责的应用")
    k.model_access_mode = body.model_access_mode

    # Replace grants atomically (deduplicated by logical model_name)
    for old in list(k.model_grants):
        await db.delete(old)
    await db.flush()

    seen: set[str] = set()
    granted_names: list[str] = []
    for item in body.grants:
        mname = item.model_name.strip()
        if not mname or mname in seen:
            continue
        seen.add(mname)
        db.add(
            AppModelGrant(
                app_id=k.id,
                model_name=mname,
                enabled=item.enabled,
                rpm_limit_override=item.rpm_limit_override,
                tpm_limit_override=item.tpm_limit_override,
            )
        )
        if item.enabled:
            granted_names.append(mname)

    k.allowed_models = "*" if body.model_access_mode == "all" else (",".join(granted_names) if granted_names else "")
    await db.commit()
    return _key_to_dict(await _load_key_full(db, key_id), include_plain=False)


@router.post("/keys/{key_id}/rotate")
async def rotate_key(
    key_id: int,
    request: Request,
    principal: AuthPrincipal = Depends(require_perm("apps:write")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    k = await _load_key_full(db, key_id)
    if not principal.can_access_app(k):
        raise HTTPException(status_code=403, detail="权限不足：当前数据范围仅允许重置自己负责的应用 Key")
    old_val = k.key_value
    new_val = f"sk-omni-{secrets.token_hex(6)}"
    k.key_value = new_val
    overrides = (
        await db.execute(select(KeyPluginOverride).where(KeyPluginOverride.key_value == old_val))
    ).scalars().all()
    for ov in overrides:
        ov.key_value = new_val
    await db.commit()
    await plugin_manager.sync_from_db(db)
    await record_admin_audit(
        db, principal, action="app.rotate_key", resource_type="app", resource_name=k.name, detail="重置应用 App Key", request=request
    )
    return _key_to_dict(await _load_key_full(db, key_id), include_plain=True)


@router.post("/keys/{key_id}/reset-budget")
async def reset_app_budget(
    key_id: int,
    request: Request,
    principal: AuthPrincipal = Depends(require_perm("apps:write")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    k = await _load_key_full(db, key_id)
    if not principal.can_access_app(k):
        raise HTTPException(status_code=403, detail="权限不足：当前数据范围仅允许操作自己负责的应用")
    prev_used = round(k.used_cny, 6)
    k.used_cny = 0.0
    k.budget_reset_at = datetime.now(timezone.utc)
    await db.commit()
    await record_admin_audit(
        db,
        principal,
        action="app.reset_budget",
        resource_type="app",
        resource_name=k.name,
        detail=f"手动清零本期消耗（原 ¥{prev_used}）",
        request=request,
    )
    return _key_to_dict(await _load_key_full(db, key_id), include_plain=False)


# ==================== LOGS & STATS ====================


async def _visible_key_filters(db: AsyncSession, principal: AuthPrincipal) -> set[str] | None:
    if principal.is_super_admin or principal.data_scope == "all":
        return None
    all_vks = (await db.execute(select(VirtualKey))).scalars().all()
    allowed: set[str] = set()
    for vk in all_vks:
        if principal.can_access_app(vk):
            allowed.add(vk.key_value)
            allowed.add(mask_app_key(vk.key_value))
            allowed.add(_mask_app_key(vk.key_value))
    return allowed


@router.get("/logs")
async def list_logs(
    tag: str = Query(default="all"),
    status: str = Query(default="all"),  # all | ok | error
    q: str = Query(default=""),
    model: str = Query(default=""),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    paginated: bool = Query(default=False),
    principal: AuthPrincipal = Depends(require_perm("logs:read")),
    db: AsyncSession = Depends(get_db),
) -> Any:
    allowed_keys = await _visible_key_filters(db, principal)
    if allowed_keys is not None and not allowed_keys:
        return {"items": [], "total": 0, "limit": limit, "offset": offset} if paginated else []

    filters: list[Any] = []
    if allowed_keys is not None:
        filters.append(AuditLog.key_value.in_(allowed_keys))
    if tag and tag != "all":
        filters.append(AuditLog.tags.contains(tag))
    if status == "ok":
        filters.append(AuditLog.status_code == 200)
    elif status == "error":
        filters.append(AuditLog.status_code != 200)
    if model.strip():
        filters.append(AuditLog.logical_model == model.strip())
    q_clean = q.strip()
    if q_clean:
        like_pat = f"%{q_clean}%"
        filters.append(
            or_(
                AuditLog.request_id.ilike(like_pat),
                AuditLog.logical_model.ilike(like_pat),
                AuditLog.provider_name.ilike(like_pat),
                AuditLog.key_value.ilike(like_pat),
                AuditLog.department.ilike(like_pat),
                AuditLog.caller_user.ilike(like_pat),
                AuditLog.caller_trace_id.ilike(like_pat),
                AuditLog.prompt_preview.ilike(like_pat),
            )
        )

    stmt = select(AuditLog).where(*filters).order_by(desc(AuditLog.id)).offset(offset).limit(limit)
    rows = (await db.execute(stmt)).scalars().all()
    items = [
        {
            "id": row.id,
            "request_id": row.request_id,
            "key_value": _mask_app_key(row.key_value),
            "logical_model": row.logical_model,
            "provider_name": row.provider_name,
            "provider_key_label": row.provider_key_label,
            "status_code": row.status_code,
            "tags": [t for t in row.tags.split(",") if t],
            "ttft_ms": row.ttft_ms,
            "total_ms": row.total_ms,
            "prompt_tokens": row.prompt_tokens,
            "completion_tokens": row.completion_tokens,
            "cost_cny": round(row.cost_cny, 6),
            "department": getattr(row, "department", "") or "默认部门",
            "caller_user": getattr(row, "caller_user", "") or "",
            "caller_trace_id": getattr(row, "caller_trace_id", "") or "",
            "prompt_preview": row.prompt_preview,
            "plugin_trace": json.loads(row.plugin_trace_json or "[]"),
            "created_at": row.created_at.isoformat() if row.created_at else None,
        }
        for row in rows
    ]
    if not paginated:
        return items
    total = (await db.scalar(select(func.count(AuditLog.id)).where(*filters))) or 0
    return {"items": items, "total": int(total), "limit": limit, "offset": offset}


@router.get("/stats", dependencies=[Depends(require_perm("overview:read"))])
async def get_stats(
    days: int | None = Query(default=None, ge=1, le=365),
    hours: int | None = Query(default=None, ge=1, le=720),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    if hours:
        since = datetime.now(timezone.utc) - timedelta(hours=hours)
    elif days:
        since = datetime.now(timezone.utc) - timedelta(days=days)
    else:
        since = None
    base_filters = [AuditLog.created_at >= since] if since is not None else []

    total_reqs = (await db.scalar(select(func.count(AuditLog.id)).where(*base_filters))) or 0
    ok_reqs = (await db.scalar(select(func.count(AuditLog.id)).where(*base_filters, AuditLog.status_code == 200))) or 0
    cache_hits = (await db.scalar(select(func.count(AuditLog.id)).where(*base_filters, AuditLog.tags.contains("cache")))) or 0
    fallback_count = (await db.scalar(select(func.count(AuditLog.id)).where(*base_filters, AuditLog.tags.contains("fallback")))) or 0
    pii_count = (await db.scalar(select(func.count(AuditLog.id)).where(*base_filters, AuditLog.tags.contains("pii")))) or 0
    blocked_count = (await db.scalar(select(func.count(AuditLog.id)).where(*base_filters, AuditLog.tags.contains("blocked")))) or 0
    total_cost = (await db.scalar(select(func.coalesce(func.sum(AuditLog.cost_cny), 0.0)).where(*base_filters))) or 0.0
    avg_ttft = (
        await db.scalar(select(func.coalesce(func.avg(AuditLog.ttft_ms), 0.0)).where(*base_filters, AuditLog.status_code == 200))
    ) or 0.0

    pv_rows = await db.execute(
        select(
            AuditLog.provider_name,
            AuditLog.provider_key_label,
            func.count(AuditLog.id),
            func.coalesce(func.sum(AuditLog.cost_cny), 0.0),
        )
        .where(*base_filters)
        .group_by(AuditLog.provider_name, AuditLog.provider_key_label)
    )
    by_provider = [
        {
            "provider": f"{r[0]} [{r[1]}]" if r[1] else r[0],
            "requests": int(r[2]),
            "cost_cny": round(float(r[3]), 6),
        }
        for r in pv_rows.all()
    ]

    model_rows = await db.execute(
        select(
            AuditLog.logical_model,
            func.count(AuditLog.id),
            func.coalesce(func.sum(AuditLog.prompt_tokens + AuditLog.completion_tokens), 0),
            func.coalesce(func.sum(AuditLog.cost_cny), 0.0),
        )
        .where(*base_filters)
        .group_by(AuditLog.logical_model)
        .order_by(desc(func.count(AuditLog.id)))
        .limit(8)
    )
    by_model = [
        {
            "model": r[0] or "unknown",
            "requests": int(r[1]),
            "tokens": int(r[2]),
            "cost_cny": round(float(r[3]), 6),
        }
        for r in model_rows.all()
    ]

    # Recent hourly timeseries (up to latest 12 active time buckets, ordered chronologically)
    recent_logs = (
        await db.execute(select(AuditLog).where(*base_filters).order_by(desc(AuditLog.id)).limit(300))
    ).scalars().all()
    bucket_map: dict[str, dict[str, Any]] = {}
    for row in reversed(recent_logs):
        if row.created_at:
            label = row.created_at.strftime("%m-%d %H:00")
        else:
            label = "未知时段"
        b = bucket_map.setdefault(
            label,
            {"label": label, "requests": 0, "errors": 0, "ttft_sum": 0, "ok_cnt": 0, "cost_cny": 0.0},
        )
        b["requests"] += 1
        b["cost_cny"] += float(row.cost_cny or 0.0)
        if row.status_code == 200:
            b["ok_cnt"] += 1
            b["ttft_sum"] += int(row.ttft_ms or 0)
        else:
            b["errors"] += 1

    timeseries = [
        {
            "label": b["label"],
            "requests": b["requests"],
            "errors": b["errors"],
            "avg_ttft_ms": int(b["ttft_sum"] / b["ok_cnt"]) if b["ok_cnt"] else 0,
            "cost_cny": round(b["cost_cny"], 6),
        }
        for b in list(bucket_map.values())[-12:]
    ]

    dept_rows = await db.execute(
        select(
            AuditLog.department,
            func.count(AuditLog.id),
            func.coalesce(func.sum(AuditLog.prompt_tokens + AuditLog.completion_tokens), 0),
            func.coalesce(func.sum(AuditLog.cost_cny), 0.0),
        )
        .where(*base_filters)
        .group_by(AuditLog.department)
        .order_by(desc(func.coalesce(func.sum(AuditLog.cost_cny), 0.0)), desc(func.count(AuditLog.id)))
    )
    by_department = [
        {
            "department": (r[0] or "").strip() or "默认部门",
            "requests": int(r[1]),
            "tokens": int(r[2]),
            "cost_cny": round(float(r[3]), 6),
        }
        for r in dept_rows.all()
    ]

    # Active provider health matrix snapshot (#7)
    enabled_providers = (
        await db.execute(
            select(Provider)
            .options(selectinload(Provider.api_keys))
            .where(Provider.enabled.is_(True))
            .order_by(Provider.id)
        )
    ).scalars().all()
    provider_health = []
    for p in enabled_providers:
        primary_k = sorted(p.api_keys or [], key=lambda x: (x.priority, x.id))[0] if p.api_keys else None
        bk = breaker_key_for_api_key(p.name, primary_k.label if primary_k else "免Key")
        provider_health.append(
            {
                "provider_id": p.id,
                "provider_name": p.name,
                "adapter_type": p.adapter_type,
                "circuit_state": circuit_breakers.get_status(bk),
                "last_health_status": (getattr(primary_k, "last_health_status", None) if primary_k else "unknown") or "unknown",
                "last_health_latency_ms": int((getattr(primary_k, "last_health_latency_ms", 0) if primary_k else p.avg_ttft_ms) or p.avg_ttft_ms or 0),
                "last_checked_at": primary_k.last_checked_at.isoformat() if (primary_k and primary_k.last_checked_at) else None,
            }
        )

    return {
        "total_requests": int(total_reqs),
        "success_rate": round((ok_reqs / total_reqs) * 100, 2) if total_reqs else 100.0,
        "cache_hits": int(cache_hits),
        "cache_hit_rate": round((cache_hits / total_reqs) * 100, 2) if total_reqs else 0.0,
        "fallback_count": int(fallback_count),
        "pii_count": int(pii_count),
        "blocked_count": int(blocked_count),
        "total_cost_cny": round(float(total_cost), 6),
        "avg_ttft_ms": int(avg_ttft),
        "active_concurrency": sum(concurrency_limiter.snapshot().values()),
        "by_provider": by_provider,
        "by_model": by_model,
        "by_department": by_department,
        "provider_health": provider_health,
        "timeseries": timeseries,
    }


# ==================== ALERT WEBHOOKS ====================


class AlertWebhookCreateRequest(BaseModel):
    name: str
    channel_type: str = "feishu"
    webhook_url: str
    enabled: bool = True
    on_budget_warn: bool = True
    on_budget_exhausted: bool = True
    on_circuit_open: bool = True
    on_security_block: bool = False
    cooldown_seconds: int = 300


class AlertWebhookUpdateRequest(BaseModel):
    name: str | None = None
    channel_type: str | None = None
    webhook_url: str | None = None
    enabled: bool | None = None
    on_budget_warn: bool | None = None
    on_budget_exhausted: bool | None = None
    on_circuit_open: bool | None = None
    on_security_block: bool | None = None
    cooldown_seconds: int | None = None


def _alert_to_dict(a: AlertWebhook) -> dict[str, Any]:
    return {
        "id": a.id,
        "name": a.name,
        "channel_type": a.channel_type,
        "webhook_url": a.webhook_url,
        "enabled": a.enabled,
        "on_budget_warn": a.on_budget_warn,
        "on_budget_exhausted": a.on_budget_exhausted,
        "on_circuit_open": a.on_circuit_open,
        "on_security_block": a.on_security_block,
        "cooldown_seconds": a.cooldown_seconds,
        "last_triggered_at": a.last_triggered_at.isoformat() if a.last_triggered_at else None,
        "created_at": a.created_at.isoformat() if a.created_at else None,
    }


@router.get("/alerts", dependencies=[Depends(require_perm("overview:read"))])
async def list_alerts(db: AsyncSession = Depends(get_db)) -> list[dict[str, Any]]:
    rows = (await db.execute(select(AlertWebhook).order_by(desc(AlertWebhook.id)))).scalars().all()
    return [_alert_to_dict(a) for a in rows]


@router.post("/alerts", dependencies=[Depends(require_perm("alerts:write"))])
async def create_alert(body: AlertWebhookCreateRequest, db: AsyncSession = Depends(get_db)) -> dict[str, Any]:
    if body.channel_type not in {"feishu", "dingtalk", "wecom", "generic"}:
        raise HTTPException(status_code=400, detail="不支持的告警通道类型")
    validated_url = validate_upstream_base_url(body.webhook_url, "custom_openai")
    if not validated_url:
        raise HTTPException(status_code=400, detail="Webhook URL 不能为空")
    a = AlertWebhook(
        name=body.name.strip() or "告警通道",
        channel_type=body.channel_type,
        webhook_url=validated_url,
        enabled=body.enabled,
        on_budget_warn=body.on_budget_warn,
        on_budget_exhausted=body.on_budget_exhausted,
        on_circuit_open=body.on_circuit_open,
        on_security_block=body.on_security_block,
        cooldown_seconds=max(10, min(86400, body.cooldown_seconds)),
    )
    db.add(a)
    await db.commit()
    await db.refresh(a)
    await alert_dispatcher.sync_enabled_count(db)
    return _alert_to_dict(a)


@router.patch("/alerts/{alert_id}", dependencies=[Depends(require_perm("alerts:write"))])
async def update_alert(
    alert_id: int,
    body: AlertWebhookUpdateRequest,
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    a = await db.get(AlertWebhook, alert_id)
    if a is None:
        raise HTTPException(status_code=404, detail="告警通道不存在")
    data = body.model_dump(exclude_none=True)
    if "webhook_url" in data:
        data["webhook_url"] = validate_upstream_base_url(str(data["webhook_url"]), "custom_openai")
    if "cooldown_seconds" in data:
        data["cooldown_seconds"] = max(10, min(86400, int(data["cooldown_seconds"])))
    for field, val in data.items():
        setattr(a, field, val.strip() if isinstance(val, str) else val)
    await db.commit()
    await db.refresh(a)
    await alert_dispatcher.sync_enabled_count(db)
    return _alert_to_dict(a)


@router.delete("/alerts/{alert_id}", dependencies=[Depends(require_perm("alerts:write"))])
async def delete_alert(alert_id: int, db: AsyncSession = Depends(get_db)) -> dict[str, Any]:
    a = await db.get(AlertWebhook, alert_id)
    if a is None:
        raise HTTPException(status_code=404, detail="告警通道不存在")
    await db.delete(a)
    await db.commit()
    await alert_dispatcher.sync_enabled_count(db)
    return {"ok": True, "deleted_id": alert_id}


@router.post("/alerts/{alert_id}/test", dependencies=[Depends(require_perm("alerts:write"))])
async def test_alert(alert_id: int, db: AsyncSession = Depends(get_db)) -> dict[str, Any]:
    a = await db.get(AlertWebhook, alert_id)
    if a is None:
        raise HTTPException(status_code=404, detail="告警通道不存在")
    ok, detail = await alert_dispatcher.send_single(
        a,
        event="test_ping",
        severity="info",
        title="OmniGate 告警连通性测试",
        detail=f"来自告警通道「{a.name}」的测试通知，收到即表示配置正常。",
    )
    return {"ok": ok, "detail": detail}


# ==================== PROMPT HUB TEMPLATES ====================


class PromptTemplateCreateRequest(BaseModel):
    name: str
    description: str = ""
    content: str
    target_scope: str = "global"
    inject_mode: str = "prepend"
    enabled: bool = True


class PromptTemplateUpdateRequest(BaseModel):
    name: str | None = None
    description: str | None = None
    content: str | None = None
    target_scope: str | None = None
    inject_mode: str | None = None
    enabled: bool | None = None


def _prompt_to_dict(pt: PromptTemplate) -> dict[str, Any]:
    return {
        "id": pt.id,
        "name": pt.name,
        "description": pt.description,
        "version": pt.version,
        "content": pt.content,
        "target_scope": pt.target_scope,
        "inject_mode": pt.inject_mode,
        "enabled": pt.enabled,
        "updated_at": pt.updated_at.isoformat() if pt.updated_at else None,
        "created_at": pt.created_at.isoformat() if pt.created_at else None,
    }


@router.get("/prompts", dependencies=[Depends(require_perm("prompts:read"))])
async def list_prompts(db: AsyncSession = Depends(get_db)) -> list[dict[str, Any]]:
    rows = (await db.execute(select(PromptTemplate).order_by(desc(PromptTemplate.id)))).scalars().all()
    return [_prompt_to_dict(r) for r in rows]


@router.post("/prompts", dependencies=[Depends(require_perm("prompts:write"))])
async def create_prompt(body: PromptTemplateCreateRequest, db: AsyncSession = Depends(get_db)) -> dict[str, Any]:
    if body.inject_mode not in {"prepend", "append", "replace"}:
        raise HTTPException(status_code=400, detail="不支持的注入模式")
    pt = PromptTemplate(
        name=body.name.strip(),
        description=body.description.strip(),
        version=1,
        content=body.content.strip(),
        target_scope=body.target_scope.strip() or "global",
        inject_mode=body.inject_mode,
        enabled=body.enabled,
    )
    db.add(pt)
    try:
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise HTTPException(status_code=409, detail=f"Prompt 模板名称已存在: {body.name}") from exc
    await db.refresh(pt)
    return _prompt_to_dict(pt)


@router.patch("/prompts/{prompt_id}", dependencies=[Depends(require_perm("prompts:write"))])
async def update_prompt(
    prompt_id: int,
    body: PromptTemplateUpdateRequest,
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    pt = await db.get(PromptTemplate, prompt_id)
    if pt is None:
        raise HTTPException(status_code=404, detail="Prompt 模板不存在")
    data = body.model_dump(exclude_none=True)
    if "inject_mode" in data and data["inject_mode"] not in {"prepend", "append", "replace"}:
        raise HTTPException(status_code=400, detail="不支持的注入模式")
    content_changed = "content" in data and str(data["content"]).strip() != pt.content
    for field, val in data.items():
        setattr(pt, field, val.strip() if isinstance(val, str) else val)
    if content_changed:
        pt.version = int(pt.version or 1) + 1
    try:
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise HTTPException(status_code=409, detail="Prompt 模板名称重复") from exc
    await db.refresh(pt)
    return _prompt_to_dict(pt)


@router.delete("/prompts/{prompt_id}", dependencies=[Depends(require_perm("prompts:write"))])
async def delete_prompt(prompt_id: int, db: AsyncSession = Depends(get_db)) -> dict[str, Any]:
    pt = await db.get(PromptTemplate, prompt_id)
    if pt is None:
        raise HTTPException(status_code=404, detail="Prompt 模板不存在")
    await db.delete(pt)
    await db.commit()
    return {"ok": True, "deleted_id": prompt_id}


# ==================== BILLING CSV EXPORT ====================


@router.get("/billing/export")
async def export_billing_csv(
    days: int | None = Query(default=30, ge=1, le=365),
    principal: AuthPrincipal = Depends(require_perm("billing:export")),
    db: AsyncSession = Depends(get_db),
) -> Response:
    allowed_keys = await _visible_key_filters(db, principal)
    since = (datetime.now(timezone.utc) - timedelta(days=days)) if days else None
    stmt = select(AuditLog).order_by(desc(AuditLog.id)).limit(5000)
    if allowed_keys is not None:
        if not allowed_keys:
            rows = []
        else:
            stmt = stmt.where(AuditLog.key_value.in_(allowed_keys))
            if since is not None:
                stmt = stmt.where(AuditLog.created_at >= since)
            rows = (await db.execute(stmt)).scalars().all()
    else:
        if since is not None:
            stmt = stmt.where(AuditLog.created_at >= since)
        rows = (await db.execute(stmt)).scalars().all()

    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(
        [
            "时间(UTC)",
            "Request ID",
            "部门(成本中心)",
            "应用 Key(脱敏)",
            "调用用户",
            "业务 Trace ID",
            "对外模型",
            "命中供应商",
            "API Key 标签",
            "HTTP 状态",
            "首字延迟(ms)",
            "总耗时(ms)",
            "输入 Tokens",
            "输出 Tokens",
            "费用(CNY)",
            "标签",
        ]
    )
    for r in rows:
        writer.writerow(
            [
                r.created_at.strftime("%Y-%m-%d %H:%M:%S") if r.created_at else "",
                r.request_id,
                getattr(r, "department", "") or "默认部门",
                _mask_app_key(r.key_value),
                getattr(r, "caller_user", "") or "",
                getattr(r, "caller_trace_id", "") or "",
                r.logical_model,
                r.provider_name,
                r.provider_key_label,
                r.status_code,
                r.ttft_ms,
                r.total_ms,
                r.prompt_tokens,
                r.completion_tokens,
                f"{r.cost_cny:.6f}",
                r.tags,
            ]
        )

    csv_bytes = ("\ufeff" + buf.getvalue()).encode("utf-8")
    filename = f"omnigate_billing_{datetime.now().strftime('%Y%m%d_%H%M%S')}.csv"
    return Response(
        content=csv_bytes,
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


# ==================== RBAC ROLES, PERMISSIONS & ADMIN USERS ====================

_SAFE_ROLE_CODE_RE = re.compile(r"^[a-z][a-z0-9_]{1,40}$")


class RoleCreateRequest(BaseModel):
    code: str
    name: str
    description: str = ""
    data_scope: str = "all"  # all | own
    permissions: list[str] = []


class RoleUpdateRequest(BaseModel):
    name: str | None = None
    description: str | None = None
    data_scope: str | None = None
    permissions: list[str] | None = None


def _role_to_dict(r: Role, member_count: int = 0, extra_codes: set[str] | None = None) -> dict[str, Any]:
    try:
        raw_perms = json.loads(r.permissions_json or "[]")
    except Exception:
        raw_perms = []
    raw_list = raw_perms if isinstance(raw_perms, list) else []
    return {
        "id": r.id,
        "code": r.code,
        "name": r.name,
        "description": r.description,
        "is_system": r.is_system,
        "data_scope": r.data_scope or "all",
        "permissions": expand_permissions(raw_list, extra_codes),
        "is_wildcard": "*" in raw_list,
        "member_count": member_count,
        "updated_at": r.updated_at.isoformat() if r.updated_at else None,
        "created_at": r.created_at.isoformat() if r.created_at else None,
    }


@router.get("/rbac/permissions")
async def list_permission_catalog() -> list[dict[str, Any]]:
    return PERMISSION_GROUPS


@router.get("/rbac/permission-tree", dependencies=[Depends(require_perm("rbac:manage"))])
async def get_permission_tree(db: AsyncSession = Depends(get_db)) -> list[dict[str, Any]]:
    rows = list((await db.execute(select(MenuItem).order_by(MenuItem.sort_order, MenuItem.id))).scalars().all())
    return build_menu_tree(rows)


_SAFE_MENU_CODE_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9_-]{1,60}$")
_SAFE_PERM_CODE_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9_.:-]{1,78}$")


class MenuCreateRequest(BaseModel):
    parent_id: int | None = None
    code: str
    name: str
    node_type: str = "menu"  # directory | menu | button
    route_type: str = "builtin"  # builtin | iframe | external
    component_key: str = ""
    external_url: str = ""
    perm_code: str = ""
    icon: str = ""
    sort_order: int = 100
    visible: bool = True
    enabled: bool = True
    description: str = ""


class MenuUpdateRequest(BaseModel):
    parent_id: int | None = None
    clear_parent: bool = False
    name: str | None = None
    route_type: str | None = None
    component_key: str | None = None
    external_url: str | None = None
    perm_code: str | None = None
    icon: str | None = None
    sort_order: int | None = None
    visible: bool | None = None
    enabled: bool | None = None
    description: str | None = None


def _validate_menu_url(url: str, route_type: str) -> str:
    cleaned = (url or "").strip()
    if route_type not in {"iframe", "external"}:
        return cleaned
    if not cleaned:
        raise HTTPException(status_code=400, detail="内嵌页面或外链菜单必须填写目标 URL")
    low = cleaned.lower()
    if low.startswith(("javascript:", "data:", "vbscript:")):
        raise HTTPException(status_code=400, detail="不允许使用不安全的 URL 协议")
    if not (cleaned.startswith("/") or low.startswith(("http://", "https://"))):
        raise HTTPException(status_code=400, detail="URL 必须以 /（站内路径）或 http://、https:// 开头")
    return cleaned


@router.get("/rbac/menus", dependencies=[Depends(require_perm("rbac:manage"))])
async def list_rbac_menus(db: AsyncSession = Depends(get_db)) -> dict[str, Any]:
    rows = list((await db.execute(select(MenuItem).order_by(MenuItem.sort_order, MenuItem.id))).scalars().all())
    return {
        "items": [serialize_menu_row(r) for r in rows],
        "tree": build_menu_tree(rows),
    }


@router.post("/rbac/menus")
async def create_rbac_menu(
    body: MenuCreateRequest,
    request: Request,
    principal: AuthPrincipal = Depends(require_perm("rbac:manage")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    code = body.code.strip()
    if not _SAFE_MENU_CODE_RE.match(code):
        raise HTTPException(status_code=400, detail="资源标识仅支持字母开头，含字母/数字/下划线/短横线（2~61位）")
    if body.node_type not in {"directory", "menu", "button"}:
        raise HTTPException(status_code=400, detail="节点类型仅支持 directory / menu / button")
    if body.route_type not in {"builtin", "iframe", "external"}:
        raise HTTPException(status_code=400, detail="打开方式仅支持 builtin / iframe / external")

    if body.parent_id is not None:
        parent = await db.get(MenuItem, body.parent_id)
        if parent is None:
            raise HTTPException(status_code=400, detail="上级节点不存在")
        if body.node_type == "button" and parent.node_type != "menu":
            raise HTTPException(status_code=400, detail="按钮权限必须挂在「菜单」节点下")
        if body.node_type == "menu" and parent.node_type != "directory":
            raise HTTPException(status_code=400, detail="菜单的上级只能是「目录」节点（或留空作为顶级菜单）")
        if body.node_type == "directory":
            raise HTTPException(status_code=400, detail="目录仅支持作为顶级分组节点")

    ext_url = _validate_menu_url(body.external_url, body.route_type if body.node_type == "menu" else "builtin")
    perm_code = body.perm_code.strip()
    if not perm_code and body.node_type in {"menu", "button"}:
        prefix = "menu" if body.node_type == "menu" else "btn"
        perm_code = f"{prefix}:{code.lower()}"
    if perm_code and not _SAFE_PERM_CODE_RE.match(perm_code):
        raise HTTPException(status_code=400, detail="权限标识格式不合法（示例：reports:read 或 menu:grafana）")

    comp_key = body.component_key.strip() if body.node_type == "menu" and body.route_type == "builtin" else ""
    item = MenuItem(
        parent_id=body.parent_id,
        code=code,
        name=body.name.strip() or code,
        node_type=body.node_type,
        route_type=body.route_type if body.node_type == "menu" else "builtin",
        component_key=comp_key,
        external_url=ext_url,
        perm_code=perm_code if body.node_type != "directory" else "",
        icon=body.icon.strip(),
        sort_order=int(body.sort_order),
        visible=bool(body.visible),
        enabled=bool(body.enabled),
        is_system=False,
        description=body.description.strip(),
    )
    db.add(item)
    try:
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise HTTPException(status_code=409, detail=f"资源标识已存在: {code}") from exc
    await db.refresh(item)
    await record_admin_audit(
        db,
        principal,
        action="menu.create",
        resource_type="menu",
        resource_name=f"{item.name} ({item.code})",
        detail=f"type={item.node_type}, route={item.route_type}, perm={item.perm_code or '-'}",
        request=request,
    )
    return serialize_menu_row(item)


@router.patch("/rbac/menus/{menu_id}")
async def update_rbac_menu(
    menu_id: int,
    body: MenuUpdateRequest,
    request: Request,
    principal: AuthPrincipal = Depends(require_perm("rbac:manage")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    item = await db.get(MenuItem, menu_id)
    if item is None:
        raise HTTPException(status_code=404, detail="菜单资源不存在")

    if body.clear_parent:
        if item.node_type == "button":
            raise HTTPException(status_code=400, detail="按钮必须归属于某个菜单节点")
        item.parent_id = None
    elif body.parent_id is not None and body.parent_id != item.parent_id:
        if body.parent_id == item.id:
            raise HTTPException(status_code=400, detail="不能将自身设为上级节点")
        parent = await db.get(MenuItem, body.parent_id)
        if parent is None:
            raise HTTPException(status_code=400, detail="上级节点不存在")
        if item.node_type == "button" and parent.node_type != "menu":
            raise HTTPException(status_code=400, detail="按钮权限必须挂在「菜单」节点下")
        if item.node_type == "menu" and parent.node_type != "directory":
            raise HTTPException(status_code=400, detail="菜单的上级只能是「目录」节点")
        item.parent_id = body.parent_id

    if body.name is not None and body.name.strip():
        item.name = body.name.strip()
    if body.route_type is not None and item.node_type == "menu":
        if body.route_type not in {"builtin", "iframe", "external"}:
            raise HTTPException(status_code=400, detail="打开方式仅支持 builtin / iframe / external")
        item.route_type = body.route_type
    if body.component_key is not None and item.node_type == "menu":
        item.component_key = body.component_key.strip()
    if body.external_url is not None and item.node_type == "menu":
        item.external_url = _validate_menu_url(body.external_url, item.route_type)
    elif item.node_type == "menu" and item.route_type in {"iframe", "external"}:
        item.external_url = _validate_menu_url(item.external_url, item.route_type)
    if body.perm_code is not None and item.node_type != "directory":
        pc = body.perm_code.strip()
        if pc and not _SAFE_PERM_CODE_RE.match(pc):
            raise HTTPException(status_code=400, detail="权限标识格式不合法")
        item.perm_code = pc
    if body.icon is not None:
        item.icon = body.icon.strip()
    if body.sort_order is not None:
        item.sort_order = int(body.sort_order)
    if body.visible is not None:
        item.visible = bool(body.visible)
    if body.enabled is not None:
        if item.code == "menu_rbac" and not body.enabled:
            raise HTTPException(status_code=400, detail="系统核心「权限中心」菜单不可停用，以防管理员被锁定")
        item.enabled = bool(body.enabled)
    if body.description is not None:
        item.description = body.description.strip()

    await db.commit()
    await db.refresh(item)
    await record_admin_audit(
        db,
        principal,
        action="menu.update",
        resource_type="menu",
        resource_name=f"{item.name} ({item.code})",
        detail=f"sort={item.sort_order}, visible={item.visible}, enabled={item.enabled}",
        request=request,
    )
    return serialize_menu_row(item)


@router.delete("/rbac/menus/{menu_id}")
async def delete_rbac_menu(
    menu_id: int,
    request: Request,
    principal: AuthPrincipal = Depends(require_perm("rbac:manage")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    item = await db.get(MenuItem, menu_id)
    if item is None:
        raise HTTPException(status_code=404, detail="菜单资源不存在")
    if item.is_system:
        raise HTTPException(status_code=400, detail="系统内置菜单/按钮不可删除，如需隐藏请关闭「显示」或「启用」开关")
    child_cnt = (await db.scalar(select(func.count(MenuItem.id)).where(MenuItem.parent_id == menu_id))) or 0
    if child_cnt > 0:
        raise HTTPException(status_code=400, detail=f"该节点下仍有 {child_cnt} 个子节点，请先删除或移走子节点")
    label = f"{item.name} ({item.code})"
    await db.delete(item)
    await db.commit()
    await record_admin_audit(
        db, principal, action="menu.delete", resource_type="menu", resource_name=label, request=request
    )
    return {"ok": True, "deleted_id": menu_id}


@router.get("/rbac/roles", dependencies=[Depends(require_perm("rbac:manage"))])
async def list_roles(db: AsyncSession = Depends(get_db)) -> list[dict[str, Any]]:
    roles = (await db.execute(select(Role).order_by(desc(Role.is_system), Role.id))).scalars().all()
    _, extra_codes = await get_all_menus_and_perm_codes(db)
    counts_rows = (
        await db.execute(select(AdminUser.role, func.count(AdminUser.id)).group_by(AdminUser.role))
    ).all()
    count_map = {str(r[0]): int(r[1]) for r in counts_rows}
    return [_role_to_dict(r, count_map.get(r.code, 0), extra_codes) for r in roles]


@router.post("/rbac/roles")
async def create_role(
    body: RoleCreateRequest,
    request: Request,
    principal: AuthPrincipal = Depends(require_perm("rbac:manage")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    code = body.code.strip().lower()
    if not _SAFE_ROLE_CODE_RE.match(code):
        raise HTTPException(status_code=400, detail="角色标识仅支持小写字母开头，含小写字母/数字/下划线（2~41位）")
    if body.data_scope not in {"all", "own"}:
        raise HTTPException(status_code=400, detail="数据范围仅支持 all 或 own")
    _, extra_codes = await get_all_menus_and_perm_codes(db)
    cleaned_perms = expand_permissions(body.permissions, extra_codes)
    r = Role(
        code=code,
        name=body.name.strip() or code,
        description=body.description.strip(),
        is_system=False,
        data_scope=body.data_scope,
        permissions_json=json.dumps(cleaned_perms, ensure_ascii=False),
    )
    db.add(r)
    try:
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise HTTPException(status_code=409, detail=f"角色标识已存在: {code}") from exc
    await db.refresh(r)
    await record_admin_audit(
        db,
        principal,
        action="role.create",
        resource_type="role",
        resource_name=f"{r.name} ({r.code})",
        detail=f"data_scope={r.data_scope}, perms={len(cleaned_perms)}",
        request=request,
    )
    return _role_to_dict(r, 0, extra_codes)


@router.patch("/rbac/roles/{role_id}")
async def update_role(
    role_id: int,
    body: RoleUpdateRequest,
    request: Request,
    principal: AuthPrincipal = Depends(require_perm("rbac:manage")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    r = await db.get(Role, role_id)
    if r is None:
        raise HTTPException(status_code=404, detail="角色不存在")
    _, extra_codes = await get_all_menus_and_perm_codes(db)
    if body.name is not None and body.name.strip():
        r.name = body.name.strip()
    if body.description is not None:
        r.description = body.description.strip()
    if r.code != "super_admin":
        if body.data_scope is not None:
            if body.data_scope not in {"all", "own"}:
                raise HTTPException(status_code=400, detail="数据范围仅支持 all 或 own")
            r.data_scope = body.data_scope
        if body.permissions is not None:
            cleaned_perms = expand_permissions(body.permissions, extra_codes)
            r.permissions_json = json.dumps(cleaned_perms, ensure_ascii=False)
    await db.commit()
    await db.refresh(r)
    cnt = (await db.scalar(select(func.count(AdminUser.id)).where(AdminUser.role == r.code))) or 0
    await record_admin_audit(
        db,
        principal,
        action="role.update",
        resource_type="role",
        resource_name=f"{r.name} ({r.code})",
        detail=f"data_scope={r.data_scope}",
        request=request,
    )
    return _role_to_dict(r, int(cnt), extra_codes)


@router.delete("/rbac/roles/{role_id}")
async def delete_role(
    role_id: int,
    request: Request,
    principal: AuthPrincipal = Depends(require_perm("rbac:manage")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    r = await db.get(Role, role_id)
    if r is None:
        raise HTTPException(status_code=404, detail="角色不存在")
    if r.is_system:
        raise HTTPException(status_code=400, detail="系统预置角色不可删除")
    bound_cnt = (await db.scalar(select(func.count(AdminUser.id)).where(AdminUser.role == r.code))) or 0
    if bound_cnt > 0:
        raise HTTPException(status_code=400, detail=f"该角色下仍有 {bound_cnt} 名成员，请先调整成员角色后再删除")
    rlabel = f"{r.name} ({r.code})"
    await db.delete(r)
    await db.commit()
    await record_admin_audit(
        db, principal, action="role.delete", resource_type="role", resource_name=rlabel, request=request
    )
    return {"ok": True, "deleted_id": role_id}


class AdminUserCreateRequest(BaseModel):
    username: str
    display_name: str = ""
    password: str
    role: str = "developer"
    allowed_app_ids: list[int] = []


class AdminUserUpdateRequest(BaseModel):
    display_name: str | None = None
    password: str | None = None
    role: str | None = None
    allowed_app_ids: list[int] | None = None
    active: bool | None = None


def _admin_user_to_dict(u: AdminUser, role_map: dict[str, Role] | None = None) -> dict[str, Any]:
    try:
        app_ids = json.loads(u.allowed_app_ids_json or "[]")
        if not isinstance(app_ids, list):
            app_ids = []
    except Exception:
        app_ids = []
    r_obj = (role_map or {}).get(u.role)
    return {
        "id": u.id,
        "username": u.username,
        "display_name": u.display_name or u.username,
        "role": u.role,
        "role_name": r_obj.name if r_obj else u.role,
        "data_scope": (r_obj.data_scope if r_obj else "all") or "all",
        "allowed_app_ids": [int(x) for x in app_ids if str(x).isdigit()],
        "active": u.active,
        "last_login_at": u.last_login_at.isoformat() if u.last_login_at else None,
        "created_at": u.created_at.isoformat() if u.created_at else None,
    }


@router.get("/users", dependencies=[Depends(require_perm("rbac:manage"))])
async def list_admin_users(db: AsyncSession = Depends(get_db)) -> list[dict[str, Any]]:
    rows = (await db.execute(select(AdminUser).order_by(AdminUser.id))).scalars().all()
    roles = {r.code: r for r in (await db.execute(select(Role))).scalars().all()}
    return [_admin_user_to_dict(u, roles) for u in rows]


@router.post("/users")
async def create_admin_user(
    body: AdminUserCreateRequest,
    request: Request,
    principal: AuthPrincipal = Depends(require_perm("rbac:manage")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    uname = body.username.strip()
    if len(uname) < 2:
        raise HTTPException(status_code=400, detail="用户名长度不能少于 2 位")
    if len(body.password) < 6:
        raise HTTPException(status_code=400, detail="密码长度不能少于 6 位")
    role_row = (await db.execute(select(Role).where(Role.code == body.role.strip()))).scalar_one_or_none()
    if role_row is None:
        raise HTTPException(status_code=400, detail=f"角色不存在: {body.role}")
    u = AdminUser(
        username=uname,
        display_name=body.display_name.strip() or uname,
        password_hash=hash_password(body.password),
        role=role_row.code,
        allowed_app_ids_json=json.dumps(sorted(set(body.allowed_app_ids))),
        active=True,
    )
    db.add(u)
    try:
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise HTTPException(status_code=409, detail=f"用户名已存在: {uname}") from exc
    await db.refresh(u)
    await record_admin_audit(
        db,
        principal,
        action="user.create",
        resource_type="user",
        resource_name=u.username,
        detail=f"role={role_row.name} ({role_row.code}), assigned_apps={len(body.allowed_app_ids)}",
        request=request,
    )
    return _admin_user_to_dict(u, {role_row.code: role_row})


@router.patch("/users/{user_id}")
async def update_admin_user(
    user_id: int,
    body: AdminUserUpdateRequest,
    request: Request,
    principal: AuthPrincipal = Depends(require_perm("rbac:manage")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    u = await db.get(AdminUser, user_id)
    if u is None:
        raise HTTPException(status_code=404, detail="成员不存在")
    changes: list[str] = []
    if body.display_name is not None:
        u.display_name = body.display_name.strip() or u.username
    if body.role is not None:
        role_row = (await db.execute(select(Role).where(Role.code == body.role.strip()))).scalar_one_or_none()
        if role_row is None:
            raise HTTPException(status_code=400, detail=f"角色不存在: {body.role}")
        u.role = role_row.code
        changes.append(f"role={role_row.code}")
    if body.allowed_app_ids is not None:
        u.allowed_app_ids_json = json.dumps(sorted(set(body.allowed_app_ids)))
        changes.append(f"apps={len(body.allowed_app_ids)}")
    if body.active is not None:
        u.active = body.active
        changes.append(f"active={body.active}")
    if body.password:
        if len(body.password) < 6:
            raise HTTPException(status_code=400, detail="密码长度不能少于 6 位")
        u.password_hash = hash_password(body.password)
        changes.append("password_reset")
    await db.commit()
    await db.refresh(u)
    roles = {r.code: r for r in (await db.execute(select(Role))).scalars().all()}
    await record_admin_audit(
        db,
        principal,
        action="user.update",
        resource_type="user",
        resource_name=u.username,
        detail=", ".join(changes) or "更新成员资料",
        request=request,
    )
    return _admin_user_to_dict(u, roles)


@router.delete("/users/{user_id}")
async def delete_admin_user(
    user_id: int,
    request: Request,
    principal: AuthPrincipal = Depends(require_perm("rbac:manage")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    u = await db.get(AdminUser, user_id)
    if u is None:
        raise HTTPException(status_code=404, detail="成员不存在")
    uname = u.username
    await db.delete(u)
    await db.commit()
    await record_admin_audit(
        db, principal, action="user.delete", resource_type="user", resource_name=uname, request=request
    )
    return {"ok": True, "deleted_id": user_id}


@router.get("/admin-audit-logs", dependencies=[Depends(require_perm("admin_audit:read"))])
async def list_admin_audit_logs(
    resource_type: str = Query(default="all"),
    limit: int = Query(default=100, ge=1, le=300),
    db: AsyncSession = Depends(get_db),
) -> list[dict[str, Any]]:
    stmt = select(AdminAuditLog).order_by(desc(AdminAuditLog.id)).limit(limit)
    if resource_type and resource_type != "all":
        stmt = stmt.where(AdminAuditLog.resource_type == resource_type)
    rows = (await db.execute(stmt)).scalars().all()
    return [
        {
            "id": r.id,
            "actor_username": r.actor_username,
            "actor_role": r.actor_role,
            "action": r.action,
            "resource_type": r.resource_type,
            "resource_name": r.resource_name,
            "detail": r.detail,
            "client_ip": r.client_ip,
            "created_at": r.created_at.isoformat() if r.created_at else None,
        }
        for r in rows
    ]


@router.get("/admin-audit-logs/export", dependencies=[Depends(require_perm("admin_audit:read"))])
async def export_admin_audit_csv(
    resource_type: str = Query(default="all"),
    db: AsyncSession = Depends(get_db),
) -> Response:
    stmt = select(AdminAuditLog).order_by(desc(AdminAuditLog.id)).limit(2000)
    if resource_type and resource_type != "all":
        stmt = stmt.where(AdminAuditLog.resource_type == resource_type)
    rows = (await db.execute(stmt)).scalars().all()

    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["时间(UTC)", "操作人", "角色", "动作", "资源类型", "操作对象", "变更明细", "来源 IP"])
    for r in rows:
        writer.writerow(
            [
                r.created_at.strftime("%Y-%m-%d %H:%M:%S") if r.created_at else "",
                r.actor_username,
                r.actor_role,
                r.action,
                r.resource_type,
                r.resource_name,
                r.detail,
                r.client_ip,
            ]
        )
    csv_bytes = ("\ufeff" + buf.getvalue()).encode("utf-8")
    filename = f"omnigate_admin_audit_{datetime.now().strftime('%Y%m%d_%H%M%S')}.csv"
    return Response(
        content=csv_bytes,
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


# ==================== CONFIG BACKUP EXPORT / IMPORT (SANITIZED) ====================


class ConfigImportRequest(BaseModel):
    bundle: dict[str, Any]
    dry_run: bool = False


@router.get("/config/export", dependencies=[Depends(require_perm("rbac:manage"))])
async def export_config_bundle(db: AsyncSession = Depends(get_db)) -> dict[str, Any]:
    """导出脱敏后的平台配置快照（插件、Prompt 模板、角色、动态菜单），不包含任何上游密钥。"""
    plugins_rows = (await db.execute(select(PluginConfig).order_by(PluginConfig.priority))).scalars().all()
    prompts_rows = (await db.execute(select(PromptTemplate).order_by(PromptTemplate.id))).scalars().all()
    roles_rows = (await db.execute(select(Role).order_by(Role.id))).scalars().all()
    menus_rows = (await db.execute(select(MenuItem).order_by(MenuItem.sort_order, MenuItem.id))).scalars().all()
    menu_code_by_id = {m.id: m.code for m in menus_rows}

    return {
        "schema_version": "omnigate.config.v1",
        "exported_at": datetime.now(timezone.utc).isoformat(),
        "note": "已自动脱敏：不包含上游供应商 API Key、应用 App Key 与用户密码哈希",
        "plugins": [
            {
                "plugin_name": p.name,
                "enabled": p.enabled,
                "priority": p.priority,
                "fail_mode": p.fail_mode,
                "config": json.loads(p.config_json or "{}"),
            }
            for p in plugins_rows
        ],
        "prompts": [
            {
                "name": pt.name,
                "description": pt.description,
                "content": pt.content,
                "target_scope": pt.target_scope,
                "inject_mode": pt.inject_mode,
                "enabled": pt.enabled,
            }
            for pt in prompts_rows
        ],
        "roles": [
            {
                "code": r.code,
                "name": r.name,
                "description": r.description,
                "data_scope": r.data_scope,
                "permissions": json.loads(r.permissions_json or "[]"),
            }
            for r in roles_rows
            if r.code != "super_admin"
        ],
        "menus": [
            {
                "code": m.code,
                "parent_code": menu_code_by_id.get(m.parent_id) if m.parent_id else None,
                "name": m.name,
                "node_type": m.node_type,
                "route_type": m.route_type,
                "component_key": m.component_key,
                "external_url": m.external_url,
                "perm_code": m.perm_code,
                "icon": m.icon,
                "sort_order": m.sort_order,
                "visible": m.visible,
                "enabled": m.enabled,
                "description": m.description,
            }
            for m in menus_rows
        ],
    }


@router.post("/config/import")
async def import_config_bundle(
    body: ConfigImportRequest,
    request: Request,
    principal: AuthPrincipal = Depends(require_perm("rbac:manage")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    bundle = body.bundle or {}
    if bundle.get("schema_version") != "omnigate.config.v1":
        raise HTTPException(status_code=400, detail="不支持的配置快照版本（需要 omnigate.config.v1）")

    summary = {"plugins_updated": 0, "prompts_upserted": 0, "roles_upserted": 0, "menus_upserted": 0}

    # 1. Plugins
    for p_in in bundle.get("plugins", []) or []:
        pname = str(p_in.get("plugin_name") or p_in.get("name") or "").strip()
        if not pname:
            continue
        row = await db.get(PluginConfig, pname)
        if row is not None:
            summary["plugins_updated"] += 1
            if not body.dry_run:
                row.enabled = bool(p_in.get("enabled", row.enabled))
                if p_in.get("priority") is not None:
                    row.priority = int(p_in["priority"])
                if p_in.get("fail_mode") in {"closed", "open"}:
                    row.fail_mode = p_in["fail_mode"]
                if isinstance(p_in.get("config"), dict):
                    row.config_json = json.dumps(p_in["config"], ensure_ascii=False)

    # 2. Prompts
    existing_prompts = {pt.name: pt for pt in (await db.execute(select(PromptTemplate))).scalars().all()}
    for pt_in in bundle.get("prompts", []) or []:
        name = str(pt_in.get("name") or "").strip()
        content = str(pt_in.get("content") or "").strip()
        if not name or not content:
            continue
        summary["prompts_upserted"] += 1
        if not body.dry_run:
            cur = existing_prompts.get(name)
            if cur is None:
                db.add(
                    PromptTemplate(
                        name=name,
                        description=str(pt_in.get("description") or ""),
                        content=content,
                        target_scope=str(pt_in.get("target_scope") or "global"),
                        inject_mode=str(pt_in.get("inject_mode") or "prepend"),
                        enabled=bool(pt_in.get("enabled", True)),
                        version=1,
                    )
                )
            else:
                if cur.content != content:
                    cur.version = int(cur.version or 1) + 1
                cur.content = content
                cur.description = str(pt_in.get("description") or cur.description)
                cur.target_scope = str(pt_in.get("target_scope") or cur.target_scope)
                cur.inject_mode = str(pt_in.get("inject_mode") or cur.inject_mode)
                cur.enabled = bool(pt_in.get("enabled", cur.enabled))

    # 3. Menus (upsert directories -> menus -> buttons in order)
    existing_menus = {m.code: m for m in (await db.execute(select(MenuItem))).scalars().all()}
    for m_in in bundle.get("menus", []) or []:
        code = str(m_in.get("code") or "").strip()
        if not code or not _SAFE_MENU_CODE_RE.match(code):
            continue
        summary["menus_upserted"] += 1
        if not body.dry_run:
            pcode = m_in.get("parent_code")
            pid = existing_menus[pcode].id if (pcode and pcode in existing_menus) else None
            cur_m = existing_menus.get(code)
            if cur_m is None:
                new_m = MenuItem(
                    parent_id=pid,
                    code=code,
                    name=str(m_in.get("name") or code),
                    node_type=str(m_in.get("node_type") or "menu"),
                    route_type=str(m_in.get("route_type") or "builtin"),
                    component_key=str(m_in.get("component_key") or ""),
                    external_url=_validate_menu_url(str(m_in.get("external_url") or ""), str(m_in.get("route_type") or "builtin")),
                    perm_code=str(m_in.get("perm_code") or ""),
                    icon=str(m_in.get("icon") or ""),
                    sort_order=int(m_in.get("sort_order", 100)),
                    visible=bool(m_in.get("visible", True)),
                    enabled=bool(m_in.get("enabled", True)),
                    is_system=False,
                    description=str(m_in.get("description") or ""),
                )
                db.add(new_m)
                await db.flush()
                existing_menus[code] = new_m
            else:
                cur_m.name = str(m_in.get("name") or cur_m.name)
                cur_m.sort_order = int(m_in.get("sort_order", cur_m.sort_order))
                cur_m.visible = bool(m_in.get("visible", cur_m.visible))
                if cur_m.code != "menu_rbac":
                    cur_m.enabled = bool(m_in.get("enabled", cur_m.enabled))
                cur_m.description = str(m_in.get("description") or cur_m.description)

    # 4. Roles
    _, extra_codes = await get_all_menus_and_perm_codes(db)
    existing_roles = {r.code: r for r in (await db.execute(select(Role))).scalars().all()}
    for r_in in bundle.get("roles", []) or []:
        rcode = str(r_in.get("code") or "").strip().lower()
        if not rcode or rcode == "super_admin" or not _SAFE_ROLE_CODE_RE.match(rcode):
            continue
        summary["roles_upserted"] += 1
        if not body.dry_run:
            perms = expand_permissions(r_in.get("permissions") or [], extra_codes)
            dscope = r_in.get("data_scope") if r_in.get("data_scope") in {"all", "own"} else "all"
            cur_r = existing_roles.get(rcode)
            if cur_r is None:
                db.add(
                    Role(
                        code=rcode,
                        name=str(r_in.get("name") or rcode),
                        description=str(r_in.get("description") or ""),
                        is_system=False,
                        data_scope=dscope,
                        permissions_json=json.dumps(perms, ensure_ascii=False),
                    )
                )
            else:
                cur_r.name = str(r_in.get("name") or cur_r.name)
                cur_r.description = str(r_in.get("description") or cur_r.description)
                cur_r.data_scope = dscope
                cur_r.permissions_json = json.dumps(perms, ensure_ascii=False)

    if not body.dry_run:
        await db.commit()
        await plugin_manager.sync_from_db(db)
        await record_admin_audit(
            db,
            principal,
            action="config.import",
            resource_type="config",
            resource_name="JSON 配置快照",
            detail=f"plugins={summary['plugins_updated']}, prompts={summary['prompts_upserted']}, roles={summary['roles_upserted']}, menus={summary['menus_upserted']}",
            request=request,
        )
    return {"ok": True, "dry_run": body.dry_run, "summary": summary}


# ==================== EXTERNAL PLUGIN SOURCE EDITOR (plugins_ext/*.py) ====================

_SAFE_PLUGIN_FILENAME_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9_]{1,60}\.py$")


class ExternalPluginSourceRequest(BaseModel):
    code: str


@router.get("/plugins/external-files", dependencies=[Depends(require_perm("plugins:ide"))])
async def list_external_plugin_files() -> list[dict[str, Any]]:
    target_dir = resolve_plugins_dir()
    target_dir.mkdir(parents=True, exist_ok=True)
    files: list[dict[str, Any]] = []
    for py_file in sorted(target_dir.glob("*.py")):
        if py_file.name.startswith("_"):
            continue
        files.append(
            {
                "filename": py_file.name,
                "code": py_file.read_text(encoding="utf-8"),
                "size_bytes": py_file.stat().st_size,
            }
        )
    return files


@router.put("/plugins/external-files/{filename}")
async def save_external_plugin_file(
    filename: str,
    body: ExternalPluginSourceRequest,
    request: Request,
    principal: AuthPrincipal = Depends(require_perm("plugins:ide")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    if not _SAFE_PLUGIN_FILENAME_RE.match(filename):
        raise HTTPException(status_code=400, detail="文件名不合法（仅允许字母开头、字母数字下划线 + .py 后缀）")
    try:
        compile(body.code, filename, "exec")
    except SyntaxError as exc:
        raise HTTPException(status_code=400, detail=f"Python 语法检查未通过（第 {exc.lineno} 行）：{exc.msg}") from exc

    target_dir = resolve_plugins_dir()
    target_dir.mkdir(parents=True, exist_ok=True)
    target_file = target_dir / filename
    target_file.write_text(body.code, encoding="utf-8")

    reload_res = load_external_plugins()
    await plugin_manager.sync_from_db(db)
    await record_admin_audit(
        db, principal, action="plugin_ide.save", resource_type="plugin", resource_name=filename, request=request
    )
    return {"ok": True, "filename": filename, "reload": reload_res}


@router.delete("/plugins/external-files/{filename}")
async def delete_external_plugin_file(
    filename: str,
    request: Request,
    principal: AuthPrincipal = Depends(require_perm("plugins:ide")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    if not _SAFE_PLUGIN_FILENAME_RE.match(filename):
        raise HTTPException(status_code=400, detail="文件名不合法")
    target_dir = resolve_plugins_dir()
    target_file = target_dir / filename
    if not target_file.exists():
        raise HTTPException(status_code=404, detail="外部插件文件不存在")
    target_file.unlink()
    reload_res = load_external_plugins()
    await plugin_manager.sync_from_db(db)
    await record_admin_audit(
        db, principal, action="plugin_ide.delete", resource_type="plugin", resource_name=filename, request=request
    )
    return {"ok": True, "deleted": filename, "reload": reload_res}


# ==================== DIAGNOSTICS: LIVE ERROR CODE CATALOG (#9) ====================


@router.get("/diagnostics/error-catalog")
async def get_error_catalog(
    _principal: AuthPrincipal = Depends(get_current_principal),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """动态汇总网关标准错误码、各策略插件默认/自定义错误码与 Agent 推荐重试策略。"""
    await plugin_manager.sync_from_db(db)
    builtin_codes: list[dict[str, Any]] = [
        {
            "code": "missing_api_key",
            "http_status": 401,
            "source": "gateway",
            "plugin": "auth_quota",
            "retryable": False,
            "message": "缺少 Authorization Bearer 应用 App Key",
            "suggestion": "请在请求头中携带 Authorization: Bearer sk-omni-...",
            "customized": False,
        },
        {
            "code": "invalid_api_key",
            "http_status": 401,
            "source": "gateway",
            "plugin": "auth_quota",
            "retryable": False,
            "message": "无效的应用 App Key",
            "suggestion": "请核对应用管理中生成的 App Key 是否正确或已被重置",
            "customized": False,
        },
        {
            "code": "app_key_expired",
            "http_status": 401,
            "source": "gateway",
            "plugin": "auth_quota",
            "retryable": False,
            "message": "应用 App Key 已过期",
            "suggestion": "请在控制台延长该应用有效期或签发新 Key",
            "customized": False,
        },
        {
            "code": "ip_not_allowed",
            "http_status": 403,
            "source": "gateway",
            "plugin": "auth_quota",
            "retryable": False,
            "message": "来源 IP 不在应用白名单内",
            "suggestion": "请将业务出口 IP 或 CIDR 网段加入该应用的 IP 白名单",
            "customized": False,
        },
        {
            "code": "model_not_allowed",
            "http_status": 403,
            "source": "gateway",
            "plugin": "auth_quota",
            "retryable": False,
            "message": "应用未获得目标模型的访问授权",
            "suggestion": "请在「应用管理 → 模型授权」中勾选目标模型",
            "customized": False,
        },
        {
            "code": "budget_exceeded",
            "http_status": 402,
            "source": "gateway",
            "plugin": "auth_quota",
            "retryable": False,
            "message": "应用预算已耗尽或已被并发请求占满",
            "suggestion": "请提高应用预算上限、等待日/月周期重置或手动清零本期消耗",
            "customized": False,
        },
        {
            "code": "concurrency_limit_exceeded",
            "http_status": 429,
            "source": "gateway",
            "plugin": "auth_quota",
            "retryable": True,
            "message": "应用在途并发请求数超过上限",
            "suggestion": "建议 Agent 按 Retry-After 或指数退避稍后重试，或调高应用最大并发数",
            "customized": False,
        },
        {
            "code": "rate_limit_exceeded",
            "http_status": 429,
            "source": "gateway",
            "plugin": "rate_limit",
            "retryable": True,
            "message": "触发 RPM / TPM 滑动窗口限流",
            "suggestion": "遵循响应头 Retry-After 秒数退避重试",
            "customized": False,
        },
        {
            "code": "context_window_exceeded",
            "http_status": 400,
            "source": "gateway",
            "plugin": "context_guard",
            "retryable": False,
            "message": "输入上下文 Token 超过上限",
            "suggestion": "精简历史消息，或在策略中心将 context_guard 设为智能裁剪模式",
            "customized": False,
        },
        {
            "code": "prompt_injection_detected",
            "http_status": 403,
            "source": "gateway",
            "plugin": "prompt_injection_guard",
            "retryable": False,
            "message": "检测到高危提示词注入攻击模式",
            "suggestion": "清洗用户输入中疑似越权/套取系统提示词的文本",
            "customized": False,
        },
        {
            "code": "all_keys_unavailable",
            "http_status": 503,
            "source": "gateway",
            "plugin": "router_fallback",
            "retryable": True,
            "message": "主备 API Key 及降级通道均不可用或熔断",
            "suggestion": "退避重试或检查供应商管理中的熔断器与余额状态",
            "customized": False,
        },
        {
            "code": "upstream_error",
            "http_status": 502,
            "source": "upstream",
            "plugin": "upstream",
            "retryable": True,
            "message": "上游供应商返回异常（429/5xx 可重试，400 不建议重试）",
            "suggestion": "检查响应 JSON 中 error.retryable 布尔值决定是否自动重试",
            "customized": False,
        },
    ]

    # Overlay live plugin custom error code / message overrides
    plugin_overrides: list[dict[str, Any]] = []
    for item in plugin_manager.resolve_all(None):
        c_code = str(item.config.get("custom_error_code") or "").strip()
        c_msg = str(item.config.get("custom_error_message") or "").strip()
        if c_code or c_msg:
            plugin_overrides.append(
                {
                    "code": c_code or item.plugin.default_error_code,
                    "http_status": 403 if "guard" in item.plugin.name else 429 if "limit" in item.plugin.name else 400,
                    "source": "gateway",
                    "plugin": item.plugin.name,
                    "retryable": "limit" in item.plugin.name or "router" in item.plugin.name,
                    "message": c_msg or item.plugin.default_error_message,
                    "suggestion": f"由策略「{item.plugin.title}」自定义覆盖",
                    "customized": True,
                }
            )

    return {
        "schema_sample": {
            "error": {
                "message": "应用并发请求数已达上限，请稍后重试",
                "type": "rate_limit_error",
                "code": "concurrency_limit_exceeded",
                "source": "gateway",
                "retryable": True,
                "retry_after": 60,
                "request_id": "req_a1b2c3d4e5f6",
            }
        },
        "items": plugin_overrides + builtin_codes,
    }


# ==================== MAINTENANCE: AUDIT LOG RETENTION & DB STORAGE (#10) ====================


def _resolve_sqlite_db_path() -> Path | None:
    url = settings.omnigate_database_url
    if not url.startswith("sqlite"):
        return None
    raw = url.split("///", 1)[-1]
    if not raw or raw == ":memory:":
        return None
    p = Path(raw)
    return p if p.exists() else None


@router.get("/maintenance/storage-info", dependencies=[Depends(require_perm("logs:read"))])
async def get_storage_info(db: AsyncSession = Depends(get_db)) -> dict[str, Any]:
    audit_count = int((await db.scalar(select(func.count(AuditLog.id)))) or 0)
    admin_audit_count = int((await db.scalar(select(func.count(AdminAuditLog.id)))) or 0)
    oldest_audit = await db.scalar(select(func.min(AuditLog.created_at)))
    db_path = _resolve_sqlite_db_path()
    db_size_bytes = db_path.stat().st_size if db_path else 0
    return {
        "audit_logs_count": audit_count,
        "admin_audit_logs_count": admin_audit_count,
        "oldest_audit_at": oldest_audit.isoformat() if oldest_audit else None,
        "db_size_bytes": db_size_bytes,
        "db_size_kb": round(db_size_bytes / 1024, 1),
    }


@router.post("/maintenance/cleanup-logs")
async def cleanup_expired_logs(
    body: LogCleanupRequest,
    request: Request,
    principal: AuthPrincipal = Depends(require_perm("rbac:manage")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """按保留天数安全清理历史代理审计日志与可选管理操作审计日志。"""
    db_path = _resolve_sqlite_db_path()
    size_before = db_path.stat().st_size if db_path else 0

    cutoff = datetime.now(timezone.utc) - timedelta(days=body.retention_days)
    if body.retention_days == 0:
        res_audit = await db.execute(delete(AuditLog))
    else:
        res_audit = await db.execute(delete(AuditLog).where(AuditLog.created_at < cutoff))
    deleted_audit = int(res_audit.rowcount or 0)

    deleted_admin = 0
    if body.include_admin_audit:
        if body.retention_days == 0:
            res_admin = await db.execute(delete(AdminAuditLog))
        else:
            res_admin = await db.execute(delete(AdminAuditLog).where(AdminAuditLog.created_at < cutoff))
        deleted_admin = int(res_admin.rowcount or 0)

    await db.commit()

    if body.optimize_db and settings.omnigate_database_url.startswith("sqlite"):
        try:
            await db.execute(text("PRAGMA optimize"))
            await db.commit()
        except Exception:
            pass

    await record_admin_audit(
        db,
        principal,
        action="maintenance.cleanup_logs",
        resource_type="config",
        resource_name=f"保留 {body.retention_days} 天",
        detail=f"deleted_audit={deleted_audit}, deleted_admin={deleted_admin}",
        request=request,
    )

    size_after = db_path.stat().st_size if db_path else 0
    return {
        "ok": True,
        "retention_days": body.retention_days,
        "deleted_audit_logs": deleted_audit,
        "deleted_admin_audit_logs": deleted_admin,
        "db_size_before_kb": round(size_before / 1024, 1),
        "db_size_after_kb": round(size_after / 1024, 1),
    }
