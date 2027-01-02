from __future__ import annotations

import ast
import asyncio
import copy
import csv
from datetime import datetime, timedelta, timezone
import io
import json
import math
from pathlib import Path
import re
import secrets
import time
from typing import Any

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request
from fastapi.responses import Response
from pydantic import BaseModel
from sqlalchemy import case, delete, desc, func, or_, select, text, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.config import settings
from app.core.alerts import alert_dispatcher
from app.core.circuit_breaker import circuit_breakers
from app.core.cluster import cluster_manager
from app.core.concurrency import concurrency_limiter
from app.core.config_snapshots import create_config_snapshot
from app.core.log_storage import log_storage
from app.core.plugin_engine import (
    PluginBlockError,
    PluginContext,
    get_stage_spec,
    infer_plugin_stage,
    plugin_manager,
)
from app.core.plugin_loader import load_external_plugins, resolve_plugins_dir
from app.core.pricing import is_model_in_off_peak, parse_schedule_rules
from app.core.providers import (
    breaker_key_for_api_key,
    parse_endpoint_overrides,
    provider_registry,
    validate_endpoint_override,
    validate_endpoint_overrides_map,
)
from app.core.rbac import (
    ALL_PERMISSION_CODES,
    PERMISSION_GROUPS,
    RESERVED_SUPER_ROLE_CODES,
    build_menu_tree,
    build_user_sidebar_tree,
    expand_permissions,
    serialize_menu_row,
)
from app.core.billing_rules import parse_billing_config, validate_billing_config
from app.core.async_protocols import (
    ASYNC_PROTOCOL_PRESETS,
    DEFAULT_EXTRACTORS,
    DEFAULT_STATUS_MAP,
    SKU_FAMILY_TEMPLATES,
    SKU_FAMILY_TEMPLATE_MAP,
    TERMINAL_TASK_STATUSES,
    extract_async_fields,
    list_async_protocol_presets as get_async_protocol_presets,
    merge_preset_execution_config,
    parse_execution_config,
    render_body_template,
    rewrite_task_id_in_payload,
    validate_execution_config,
    validate_execution_config_async,
)
from app.core.task_service import (
    cancel_gateway_task,
    poll_gateway_task,
    serialize_gateway_task_admin,
)
from app.core.security import (
    AuthPrincipal,
    build_totp_uri,
    canonical_http_origin,
    clear_totp_replay_for_user,
    create_admin_token,
    decrypt_secret,
    encrypt_secret,
    extract_client_ip,
    generate_totp_secret,
    get_all_menus_and_perm_codes,
    get_current_principal,
    hash_app_key,
    hash_password,
    is_encrypted_secret,
    is_hashed_app_key,
    login_rate_limiter,
    make_stored_app_key,
    mask_app_key,
    record_admin_audit,
    require_admin_auth,
    require_perm,
    require_super_admin,
    resolve_principal_from_username,
    revoke_admin_token,
    revoke_admin_token_async,
    validate_upstream_base_url,
    validate_upstream_base_url_async,
    verify_admin_credentials,
    verify_admin_token,
    verify_and_consume_totp_code,
    verify_password,
    verify_totp_code,
)
from app.core.sunset_notifier import (
    check_and_dispatch_model_sunsets,
    collect_all_recipient_emails,
    dispatch_model_sunset_notification,
    load_smtp_config,
    save_smtp_config,
    send_email_via_smtp,
)
from app.db.database import engine, get_db
from app.db.models import (
    AdminAuditLog,
    AdminUser,
    AlertWebhook,
    AppModelGrant,
    AuditLog,
    GatewayTask,
    InAppNotification,
    KeyPluginOverride,
    MenuItem,
    NotificationRead,
    PluginConfig,
    PromptTemplate,
    Provider,
    ProviderApiKey,
    ProviderModel,
    Role,
    RoutingRule,
    VirtualKey,
)
from app.plugins import rate_limit_plugin, response_cache_plugin, semantic_cache_plugin
from app.plugins.auth_quota import _atomic_reset_periodic_budget, maybe_reset_periodic_budget
from app.schemas.api_schemas import (
    AppGrantsUpdateRequest,
    AsyncProtocolSimulateRequest,
    BatchModelImportRequest,
    BatchSkuCreateRequest,
    KeyBatchStatusRequest,
    LogCleanupRequest,
    ModelBatchStatusRequest,
    ModelCreateRequest,
    ModelUpdateRequest,
    PluginDryRunRequest,
    PluginOverrideRequest,
    PluginUpdateRequest,
    ProviderApiKeyInput,
    ProviderApiKeyUpdateRequest,
    ProviderCreateRequest,
    ProviderUpdateRequest,
    RotateKeyRequest,
    VirtualKeyCreateRequest,
    VirtualKeyUpdateRequest,
)

auth_router = APIRouter(prefix="/api/auth", tags=["auth"])
router = APIRouter(prefix="/api", tags=["admin"], dependencies=[Depends(require_admin_auth)])


class AdminLoginRequest(BaseModel):
    username: str
    password: str
    totp_code: str = ""


class ChangePasswordRequest(BaseModel):
    old_password: str
    new_password: str


class TotpVerifyRequest(BaseModel):
    code: str


class TotpDisableRequest(BaseModel):
    password: str
    code: str = ""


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
            jti = str(payload.get("jti") or "")
            if jti and cluster_manager.is_distributed and await cluster_manager.has_flag(f"jwt_revoked:{jti}"):
                raise HTTPException(status_code=401, detail="登录会话已注销，请重新登录")
            uname = str(payload.get("sub") or "")
            p = await resolve_principal_from_username(
                uname,
                str(payload.get("role") or "super_admin"),
                db,
                is_env_root=(uname == settings.omnigate_admin_user),
                token_version=payload.get("tv"),
                require_token_version=True,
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
    client_ip = extract_client_ip(request) or "unknown"
    uname = body.username.strip()
    rate_key = f"{client_ip}:{uname.lower()}"
    ip_rate_key = f"ip:{client_ip}"
    allowed, retry_after = await login_rate_limiter.check_allowed_async(rate_key)
    if not allowed:
        raise HTTPException(
            status_code=429,
            detail=f"该账号登录失败次数过多，已触发安全锁定，请在 {retry_after} 秒后重试",
            headers={"Retry-After": str(retry_after)},
        )
    ip_allowed, ip_retry_after = await login_rate_limiter.check_allowed_async(ip_rate_key, max_attempts=20)
    if not ip_allowed:
        raise HTTPException(
            status_code=429,
            detail=f"当前来源 IP 登录失败过于频繁，请在 {ip_retry_after} 秒后重试",
            headers={"Retry-After": str(ip_retry_after)},
        )

    role: str | None = None
    is_env_root = False
    db_user = (await db.execute(select(AdminUser).where(AdminUser.username == uname))).scalar_one_or_none()
    if db_user is not None:
        if not db_user.active:
            raise HTTPException(status_code=403, detail="该账号已被停用，请联系超级管理员")
        if verify_password(body.password, db_user.password_hash):
            role = db_user.role
    elif verify_admin_credentials(uname, body.password):
        role = "super_admin"
        is_env_root = True

    if role is None:
        await login_rate_limiter.record_failure_async(rate_key)
        await login_rate_limiter.record_failure_async(ip_rate_key, max_attempts=20)
        raise HTTPException(status_code=401, detail="用户名或密码错误")

    # R3 / B3: Verify TOTP MFA (fail-closed on decrypt error + replay-protected step consumption)
    if db_user is not None and getattr(db_user, "totp_enabled", False):
        secret_plain = decrypt_secret(getattr(db_user, "totp_secret_enc", ""))
        if not secret_plain:
            raise HTTPException(status_code=500, detail="双因素认证密钥解密失败，已拒绝登录，请联系超级管理员重置 MFA")
        if not (body.totp_code or "").strip():
            raise HTTPException(
                status_code=401,
                detail="MFA_REQUIRED",
                headers={"X-OmniGate-MFA-Required": "true"},
            )
        if not verify_and_consume_totp_code(db_user.username, secret_plain, body.totp_code):
            await login_rate_limiter.record_failure_async(rate_key)
            await login_rate_limiter.record_failure_async(ip_rate_key, max_attempts=20)
            raise HTTPException(status_code=401, detail="双因素认证 (TOTP) 验证码无效、已过期或已使用")

    if db_user is not None:
        db_user.last_login_at = datetime.now(timezone.utc)
        await db.commit()

    await login_rate_limiter.clear_async(rate_key)
    principal = await resolve_principal_from_username(uname, role, db, is_env_root=is_env_root)
    cur_tv = int(getattr(db_user, "token_version", 1) or 1) if db_user is not None else 1
    token, expires_in = create_admin_token(uname, role=principal.role_code, token_version=cur_tv)
    await record_admin_audit(
        db,
        principal,
        action="auth.login",
        resource_type="auth",
        resource_name=uname,
        detail=f"角色 {principal.role_name} 登录控制台" + (" (MFA)" if principal.totp_enabled else ""),
        request=request,
    )
    return {
        "access_token": token,
        "token_type": "bearer",
        "expires_in": expires_in,
        **principal.to_dict(),
    }


@auth_router.post("/totp/setup")
async def setup_totp_mfa(
    principal: AuthPrincipal = Depends(get_current_principal),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    if principal.is_env_root or principal.user_id is None:
        raise HTTPException(
            status_code=400,
            detail="环境变量内置根超管不支持直接绑定 TOTP，请在「权限中心」创建独立超管成员账号后开启 MFA",
        )
    u = await db.get(AdminUser, principal.user_id)
    if u is None:
        raise HTTPException(status_code=404, detail="当前用户不存在")
    if u.totp_enabled and u.totp_secret_enc:
        raise HTTPException(status_code=400, detail="当前账号已启用 TOTP MFA，如需更换请先关闭再重新绑定")
    secret = generate_totp_secret()
    u.totp_secret_enc = encrypt_secret(secret)
    u.totp_enabled = False
    await db.commit()
    return {
        "secret": secret,
        "otpauth_uri": build_totp_uri(u.username, secret, issuer="OmniGate"),
        "totp_enabled": False,
    }


@auth_router.post("/totp/enable")
async def enable_totp_mfa(
    body: TotpVerifyRequest,
    request: Request,
    principal: AuthPrincipal = Depends(get_current_principal),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    if principal.is_env_root or principal.user_id is None:
        raise HTTPException(status_code=400, detail="环境变量根超管不支持直接启用 TOTP MFA")
    u = await db.get(AdminUser, principal.user_id)
    if u is None:
        raise HTTPException(status_code=404, detail="当前用户不存在")
    secret = decrypt_secret(u.totp_secret_enc)
    if not secret:
        raise HTTPException(status_code=400, detail="请先点击生成 TOTP 密钥")
    client_ip = extract_client_ip(request) or "unknown"
    verify_rate_key = f"auth_verify:{client_ip}:{u.username.lower()}"
    ip_rate_key = f"ip:{client_ip}"
    allowed, retry_after = login_rate_limiter.check_allowed(verify_rate_key)
    if not allowed:
        raise HTTPException(
            status_code=429,
            detail=f"安全验证失败次数过多，请在 {retry_after} 秒后重试",
            headers={"Retry-After": str(retry_after)},
        )
    if not verify_and_consume_totp_code(u.username, secret, body.code):
        login_rate_limiter.record_failure(verify_rate_key)
        login_rate_limiter.record_failure(ip_rate_key)
        raise HTTPException(status_code=400, detail="6 位动态验证码校验失败或已被使用，请等待新周期后重试")
    login_rate_limiter.clear(verify_rate_key)
    u.totp_enabled = True
    u.token_version = int(getattr(u, "token_version", 1) or 1) + 1
    await db.commit()
    new_token, expires_in = create_admin_token(u.username, role=principal.role_code, token_version=u.token_version)
    await record_admin_audit(
        db,
        principal,
        action="auth.totp_enable",
        resource_type="user",
        resource_name=u.username,
        detail="启用 TOTP 双因素认证 (MFA)",
        request=request,
    )
    return {"ok": True, "totp_enabled": True, "access_token": new_token, "expires_in": expires_in}


@auth_router.post("/totp/disable")
async def disable_totp_mfa(
    body: TotpDisableRequest,
    request: Request,
    principal: AuthPrincipal = Depends(get_current_principal),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    if principal.is_env_root or principal.user_id is None:
        raise HTTPException(status_code=400, detail="环境变量根超管未绑定 TOTP MFA")
    u = await db.get(AdminUser, principal.user_id)
    if u is None:
        raise HTTPException(status_code=404, detail="当前用户不存在")
    client_ip = extract_client_ip(request) or "unknown"
    verify_rate_key = f"auth_verify:{client_ip}:{u.username.lower()}"
    ip_rate_key = f"ip:{client_ip}"
    allowed, retry_after = login_rate_limiter.check_allowed(verify_rate_key)
    if not allowed:
        raise HTTPException(
            status_code=429,
            detail=f"安全验证失败次数过多，请在 {retry_after} 秒后重试",
            headers={"Retry-After": str(retry_after)},
        )
    if not verify_password(body.password, u.password_hash):
        login_rate_limiter.record_failure(verify_rate_key)
        login_rate_limiter.record_failure(ip_rate_key)
        raise HTTPException(status_code=400, detail="登录密码不正确")
    # B3: Require valid non-empty TOTP code when MFA is currently enabled (prevent password-only strip)
    if u.totp_enabled:
        secret = decrypt_secret(u.totp_secret_enc)
        if not secret:
            raise HTTPException(status_code=500, detail="TOTP 密钥异常，请联系超级管理员协助重置")
        if not (body.code or "").strip():
            raise HTTPException(status_code=400, detail="关闭双因素认证必须提供当前 6 位 TOTP 动态验证码")
        if not verify_and_consume_totp_code(u.username, secret, body.code):
            login_rate_limiter.record_failure(verify_rate_key)
            login_rate_limiter.record_failure(ip_rate_key)
            raise HTTPException(status_code=400, detail="TOTP 验证码不正确、已过期或已使用")
    login_rate_limiter.clear(verify_rate_key)
    u.totp_enabled = False
    u.totp_secret_enc = ""
    u.token_version = int(getattr(u, "token_version", 1) or 1) + 1
    clear_totp_replay_for_user(u.username)
    await db.commit()
    new_token, expires_in = create_admin_token(u.username, role=principal.role_code, token_version=u.token_version)
    await record_admin_audit(
        db,
        principal,
        action="auth.totp_disable",
        resource_type="user",
        resource_name=u.username,
        detail="关闭 TOTP 双因素认证 (MFA)",
        request=request,
    )
    return {"ok": True, "totp_enabled": False, "access_token": new_token, "expires_in": expires_in}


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
        revoked = await revoke_admin_token_async(token)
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
    if len(body.new_password.strip()) < 6:
        raise HTTPException(status_code=400, detail="新密码长度不能少于 6 位且不能为空白字符")
    if body.new_password == body.old_password:
        raise HTTPException(status_code=400, detail="新密码不能与原密码相同")
    if principal.is_env_root:
        raise HTTPException(status_code=400, detail="环境变量根超管密码请通过 OMNIGATE_ADMIN_PASSWORD 修改，或创建独立超管成员账号")
    u = await db.get(AdminUser, principal.user_id)
    if u is None:
        raise HTTPException(status_code=404, detail="当前用户不存在")
    client_ip = extract_client_ip(request) or "unknown"
    verify_rate_key = f"auth_verify:{client_ip}:{u.username.lower()}"
    ip_rate_key = f"ip:{client_ip}"
    allowed, retry_after = login_rate_limiter.check_allowed(verify_rate_key)
    if not allowed:
        raise HTTPException(
            status_code=429,
            detail=f"安全验证失败次数过多，请在 {retry_after} 秒后重试",
            headers={"Retry-After": str(retry_after)},
        )
    if not verify_password(body.old_password, u.password_hash):
        login_rate_limiter.record_failure(verify_rate_key)
        login_rate_limiter.record_failure(ip_rate_key)
        raise HTTPException(status_code=400, detail="原密码不正确")
    login_rate_limiter.clear(verify_rate_key)
    u.password_hash = hash_password(body.new_password)
    u.token_version = int(getattr(u, "token_version", 1) or 1) + 1
    await db.commit()
    new_token, expires_in = create_admin_token(u.username, role=principal.role_code, token_version=u.token_version)
    await record_admin_audit(
        db,
        principal,
        action="auth.change_password",
        resource_type="user",
        resource_name=u.username,
        detail="用户自助修改登录密码（历史会话已失效）",
        request=request,
    )
    return {"ok": True, "access_token": new_token, "expires_in": expires_in}


# ==================== PLUGINS ====================


@router.get("/plugins")
async def list_plugins(
    scope: str = Query(default="global"),
    principal: AuthPrincipal = Depends(require_perm("plugins:read")),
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
            if vk is not None and not principal.can_access_app(vk):
                raise HTTPException(status_code=403, detail="权限不足：当前数据范围无权查看该应用的插件策略")
            key_scope = vk.key_value if vk else "__unknown__"
        else:
            if not principal.is_super_admin and principal.data_scope != "all":
                raise HTTPException(status_code=403, detail="权限不足：仅全局数据视野可按 Key 检索插件策略")
            key_scope = scope
    resolved = plugin_manager.resolve_all(key_scope)
    out = []
    for item in resolved:
        stage_spec = get_stage_spec(item.stage)
        out.append(
            {
                "name": item.plugin.name,
                "title": item.plugin.title,
                "file_path": item.plugin.file_path,
                "description": item.plugin.description,
                "phase": item.plugin.phase,
                "stage": stage_spec.id,
                "stage_order": stage_spec.order,
                "stage_title": stage_spec.title,
                "stage_priority_min": stage_spec.priority_min,
                "stage_priority_max": stage_spec.priority_max,
                "kernel_invariant": bool(getattr(item.plugin, "kernel_invariant", False)),
                "hooks": item.plugin.hooks,
                "priority": item.priority,
                "fail_mode": item.fail_mode,
                "enabled": item.enabled,
                "overridden": item.overridden,
                "config": item.config,
                "default_priority": int(getattr(item.plugin, "default_priority", 50)),
                "default_fail_mode": str(getattr(item.plugin, "default_fail_mode", "open")),
                "default_config": copy.deepcopy(getattr(item.plugin, "default_config", None) or {}),
                "config_schema": item.plugin.config_schema,
                "default_error_code": item.plugin.default_error_code,
                "default_error_message": item.plugin.default_error_message,
                "is_external": plugin_manager.is_external(item.plugin.name),
            }
        )
    return out


@router.get("/plugins/stages", dependencies=[Depends(require_perm("plugins:read"))])
async def list_plugin_stages() -> dict[str, Any]:
    """Return the 6 immutable microkernel pipeline stages and their locked priority bounds."""
    from app.core.kernel import gateway_kernel

    return {
        "stages": plugin_manager.list_stages(),
        "kernel": gateway_kernel.status_snapshot(),
    }


@router.get("/protocols", dependencies=[Depends(require_perm("plugins:read"))])
async def list_inbound_protocols() -> dict[str, Any]:
    """Return all registered built-in and hot-reloaded external inbound protocol plugins."""
    from app.core.protocol_plugins import inbound_protocol_registry

    return {"protocols": inbound_protocol_registry.list_protocols()}


@router.get("/dataplane/contract", dependencies=[Depends(require_super_admin)])
async def get_dataplane_contract(db: AsyncSession = Depends(get_db)) -> dict[str, Any]:
    """Export versioned DataPlaneConfigBundle v1 (for Phase 2 Go data-plane sync & auditing)."""
    from app.core.dataplane_contract import build_dataplane_snapshot

    return await build_dataplane_snapshot(db)


_CORE_PROTECTED_PLUGINS = frozenset({"auth_quota", "billing_audit"})
_AUTH_QUOTA_PROTECTED_FLAGS = frozenset({"check_budget", "reject_disabled_key", "enforce_model_whitelist"})


def _validate_plugin_update_payload(
    plugin_name: str,
    principal: AuthPrincipal,
    *,
    enabled: bool | None = None,
    fail_mode: str | None = None,
    config: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    if plugin_name in _CORE_PROTECTED_PLUGINS and not principal.is_super_admin:
        if enabled is False:
            raise HTTPException(status_code=403, detail=f"安全策略：仅超级管理员可全局停用核心插件 {plugin_name}")
        if fail_mode == "open" and plugin_name == "auth_quota":
            raise HTTPException(status_code=403, detail="安全策略：仅超级管理员可将 auth_quota 降级为 Fail-Open 模式")
        if isinstance(config, dict) and plugin_name == "auth_quota":
            for flag in _AUTH_QUOTA_PROTECTED_FLAGS:
                if flag in config and config[flag] is False:
                    raise HTTPException(
                        status_code=403,
                        detail=f"安全策略：仅超级管理员可关闭核心鉴权插件开关 ({flag})",
                    )
    if fail_mode is not None and fail_mode not in {"closed", "open"}:
        raise HTTPException(status_code=400, detail="fail_mode 仅支持 closed 或 open")
    if config is None:
        return None
    if not isinstance(config, dict):
        raise HTTPException(status_code=400, detail="插件 config 必须是 JSON 对象")
    plugin_obj = plugin_manager._plugins.get(plugin_name)
    schema = getattr(plugin_obj, "config_schema", None) or []
    schema_by_key = {f["key"]: f for f in schema if isinstance(f, dict) and f.get("key")}
    sanitized = dict(config)
    for key, field in schema_by_key.items():
        if key not in sanitized:
            continue
        val = sanitized[key]
        ftype = field.get("type")
        label = field.get("label") or key
        if ftype == "boolean":
            if not isinstance(val, bool):
                raise HTTPException(status_code=400, detail=f"参数「{label}」({key}) 必须是布尔值")
        elif ftype in {"integer", "number"}:
            if isinstance(val, bool) or val is None or val == "":
                raise HTTPException(status_code=400, detail=f"参数「{label}」({key}) 必须是有效数字")
            try:
                num = float(val)
            except (TypeError, ValueError) as exc:
                raise HTTPException(status_code=400, detail=f"参数「{label}」({key}) 必须是有效数字") from exc
            if not math.isfinite(num):
                raise HTTPException(status_code=400, detail=f"参数「{label}」({key}) 必须是有限数值")
            if ftype == "integer":
                num = int(round(num))
            fmin = field.get("min")
            fmax = field.get("max")
            if fmin is not None and num < fmin:
                raise HTTPException(status_code=400, detail=f"参数「{label}」({key}) 不能小于 {fmin}")
            if fmax is not None and num > fmax:
                raise HTTPException(status_code=400, detail=f"参数「{label}」({key}) 不能大于 {fmax}")
            sanitized[key] = num
        elif ftype == "select":
            allowed_vals = {str(o.get("value")) for o in (field.get("options") or []) if isinstance(o, dict)}
            if allowed_vals and str(val) not in allowed_vals:
                raise HTTPException(status_code=400, detail=f"参数「{label}」({key}) 取值不在允许范围内")
            sanitized[key] = str(val)
        elif ftype == "string_list":
            if not isinstance(val, list):
                raise HTTPException(status_code=400, detail=f"参数「{label}」({key}) 必须是字符串数组")
            sanitized[key] = [str(x) for x in val]
        elif ftype == "string":
            if val is None or isinstance(val, (dict, list)):
                raise HTTPException(status_code=400, detail=f"参数「{label}」({key}) 必须是字符串")
            sanitized[key] = str(val)
    return sanitized


@router.patch("/plugins/{plugin_name}", dependencies=[Depends(require_perm("plugins:write"))])
async def update_plugin(
    plugin_name: str,
    body: PluginUpdateRequest,
    request: Request,
    principal: AuthPrincipal = Depends(get_current_principal),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    if not principal.is_super_admin and principal.data_scope != "all":
        raise HTTPException(status_code=403, detail="权限不足：仅全局数据视野管理员可修改全局插件配置")
    row = await db.get(PluginConfig, plugin_name)
    if row is None:
        raise HTTPException(status_code=404, detail=f"插件不存在: {plugin_name}")
    validated_config = _validate_plugin_update_payload(
        plugin_name,
        principal,
        enabled=body.enabled,
        fail_mode=body.fail_mode,
        config=body.config,
    )

    if body.enabled is not None:
        row.enabled = body.enabled
    if body.priority is not None:
        plugin_obj = plugin_manager._plugins.get(plugin_name)
        if plugin_obj is not None:
            stage_spec = get_stage_spec(infer_plugin_stage(plugin_obj))
            if not (stage_spec.priority_min <= int(body.priority) <= stage_spec.priority_max):
                raise HTTPException(
                    status_code=400,
                    detail=(
                        f"安全契约校验：插件「{plugin_obj.title or plugin_name}」属于阶段「{stage_spec.title}」，"
                        f"优先级必须落在 {stage_spec.priority_min}~{stage_spec.priority_max} 范围内，禁止跨阶段越界排序"
                    ),
                )
        row.priority = body.priority
    if body.fail_mode is not None:
        row.fail_mode = body.fail_mode
    if validated_config is not None:
        row.config_json = json.dumps(validated_config, ensure_ascii=False)

    await db.commit()
    await plugin_manager.sync_from_db(db)
    await cluster_manager.broadcast_reload("plugins", {"plugin": plugin_name})
    from app.core.config_snapshots import create_config_snapshot

    await create_config_snapshot(
        db,
        actor_username=principal.username,
        change_summary=f"更新插件配置：{plugin_name} (enabled={row.enabled})",
    )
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


@router.put("/plugins/{plugin_name}/override")
async def set_plugin_override(
    plugin_name: str,
    body: PluginOverrideRequest,
    request: Request,
    principal: AuthPrincipal = Depends(require_perm("plugins:write")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    if await db.get(PluginConfig, plugin_name) is None:
        raise HTTPException(status_code=404, detail=f"插件不存在: {plugin_name}")
    if plugin_name in {"auth_quota", "billing_audit"} and body.enabled is False and not principal.is_super_admin:
        raise HTTPException(status_code=403, detail="安全策略：禁止对单个应用关闭核心鉴权或计费审计插件")
    target_key_val = (body.key_value or "").strip()
    target_app_label = ""
    if body.app_id is not None:
        vk = await db.get(VirtualKey, body.app_id)
        if vk is None:
            raise HTTPException(status_code=404, detail="应用不存在")
        if not principal.can_access_app(vk):
            raise HTTPException(status_code=403, detail="权限不足：当前数据范围无权修改该应用的插件策略")
        target_key_val = vk.key_value
        target_app_label = vk.name
    elif target_key_val:
        if not is_hashed_app_key(target_key_val):
            key_h = hash_app_key(target_key_val)
            matched_vk = (
                await db.execute(
                    select(VirtualKey).where(
                        or_(VirtualKey.key_hash == key_h, VirtualKey.key_value == f"sha256:{key_h}")
                    )
                )
            ).scalar_one_or_none()
        else:
            matched_vk = (
                await db.execute(select(VirtualKey).where(VirtualKey.key_value == target_key_val))
            ).scalar_one_or_none()
        if matched_vk is not None:
            if not principal.can_access_app(matched_vk):
                raise HTTPException(status_code=403, detail="权限不足：当前数据范围无权修改该应用的插件策略")
            target_key_val = matched_vk.key_value
            target_app_label = matched_vk.name
        elif not principal.is_super_admin and principal.data_scope != "all":
            raise HTTPException(status_code=403, detail="权限不足：无权按原始 Key 设置插件覆盖")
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
    await cluster_manager.broadcast_reload("plugins", {"plugin": plugin_name})
    await record_admin_audit(
        db,
        principal,
        action="plugin.override",
        resource_type="plugin",
        resource_name=f"{plugin_name} ({target_app_label or body.app_id or 'custom'})",
        detail=f"enabled={body.enabled}",
        request=request,
    )
    return {"ok": True, "plugin_name": plugin_name, "app_id": body.app_id, "enabled": body.enabled}


@router.post("/plugins/cache/clear")
async def clear_response_cache(
    principal: AuthPrincipal = Depends(require_perm("plugins:write")),
) -> dict[str, Any]:
    if not principal.is_super_admin and principal.data_scope != "all":
        raise HTTPException(status_code=403, detail="权限不足：仅全局数据视野管理员可清空全平台缓存")
    await response_cache_plugin.clear_async()
    semantic_cache_plugin.clear()
    await cluster_manager.broadcast_reload("cache_clear")
    return {"ok": True}


@router.post("/plugins/reload")
async def reload_external_plugins(
    principal: AuthPrincipal = Depends(require_perm("plugins:write")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    if not principal.is_super_admin and principal.data_scope != "all":
        raise HTTPException(status_code=403, detail="权限不足：仅全局数据视野管理员可热重载外部插件")
    result = load_external_plugins()
    await plugin_manager.sync_from_db(db)
    await cluster_manager.broadcast_reload("external_plugins")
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
        extra_params={"_is_dry_run": True},
        db=db,
        key_record=vk,
    )
    if vk is not None:
        grants = list(getattr(vk, "model_grants", None) or [])
        ctx.model_grant = next((g for g in grants if g.enabled and g.model_name == ctx.logical_model), None)
    skip_mutating = {
        "auth_quota",
        "rate_limit",
        "response_cache",
        "semantic_cache",
        "cost_anomaly_guard",
        "end_user_quota",
        "agent_loop_guard",
    }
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
                ctx.add_trace(item.plugin.name, item.priority, "pre", "ok", detail, dur)
        except PluginBlockError as exc:
            dur = max(0, int((time.monotonic() - t0) * 1000))
            custom_code = str(item.config.get("custom_error_code") or "").strip()
            custom_msg = str(item.config.get("custom_error_message") or "").strip()
            blocked = True
            status_code = exc.status_code
            error_code = custom_code or exc.error_code
            error_message = custom_msg or exc.message
            ctx.add_trace(item.plugin.name, item.priority, "pre", "error", f"拦截({status_code}): {error_message}", dur)
            ctx.add_tag("blocked")
            break
        except Exception as exc:
            dur = max(0, int((time.monotonic() - t0) * 1000))
            if item.fail_mode == "closed":
                final_code, final_msg = plugin_manager._resolve_custom_error(item, "plugin_runtime_error", str(exc))
                blocked = True
                status_code = 500
                error_code = final_code
                error_message = final_msg
                ctx.blocked_code = final_code
                ctx.blocked_message = final_msg
                ctx.add_tag("blocked")
                ctx.add_trace(item.plugin.name, item.priority, "pre", "error", f"异常阻断: {final_msg}", dur)
                break
            ctx.add_trace(item.plugin.name, item.priority, "pre", "warn", f"异常放行: {exc}", dur)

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
                "weight": max(1, int(getattr(k, "weight", 1) or 1)),
                "enabled": k.enabled,
                "ready": key_ready,
                "circuit_state": circuit_breakers.get_status(bk),
                "last_health_status": getattr(k, "last_health_status", None) or "unknown",
                "last_health_latency_ms": int(getattr(k, "last_health_latency_ms", 0) or 0),
                "last_checked_at": k.last_checked_at.isoformat() if getattr(k, "last_checked_at", None) else None,
            }
        )

    provider_ready = (not adapter.preset.requires_api_key) or (ready_key_count > 0)
    endpoint_overrides = parse_endpoint_overrides(getattr(p, "endpoint_overrides_json", None))
    return {
        "id": p.id,
        "name": p.name,
        "adapter_type": p.adapter_type,
        "adapter_label": adapter.preset.label,
        "base_url": p.base_url,
        "requires_api_key": adapter.preset.requires_api_key,
        "extra_headers": extra_headers,
        "endpoint_overrides": endpoint_overrides,
        "default_endpoints": adapter.default_endpoints_map(p, "{model}"),
        "timeout_sec": p.timeout_sec,
        "region_tag": (getattr(p, "region_tag", "") or "").strip(),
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


def _validate_extra_headers(hdrs: dict[str, str] | None) -> dict[str, str]:
    clean: dict[str, str] = {}
    for k, v in (hdrs or {}).items():
        ks, vs = str(k).strip(), str(v)
        if not ks:
            continue
        if "\r" in ks or "\n" in ks or "\r" in vs or "\n" in vs:
            raise HTTPException(status_code=400, detail=f"自定义请求头 {ks} 包含非法换行符")
        clean[ks] = vs
    return clean


async def _validate_provider_endpoint_overrides(
    raw_overrides: dict[str, str] | None,
    *,
    base_url: str,
    adapter_type: str,
) -> dict[str, str]:
    try:
        cleaned = validate_endpoint_overrides_map(raw_overrides)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=f"多模态端点覆盖校验失败：{exc}") from exc
    if not cleaned:
        return {}
    adapter = provider_registry.get(adapter_type)
    probe_prov = Provider(
        name="_probe",
        adapter_type=adapter_type,
        base_url=base_url,
        endpoint_overrides_json=json.dumps(cleaned, ensure_ascii=False),
    )
    for cap in cleaned:
        resolved = adapter.resolve_endpoint(probe_prov, cap, "model-check")
        await validate_upstream_base_url_async(resolved, adapter_type, allow_ws=(cap == "realtime_ws"))
    return cleaned


async def _validate_model_endpoint_override(
    raw_override: str | None,
    *,
    provider: Provider,
    upstream_model: str,
) -> str:
    try:
        cleaned = validate_endpoint_override(raw_override, capability="")
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=f"模型上游接口覆盖校验失败：{exc}") from exc
    if not cleaned:
        return ""
    lower = cleaned.lower()
    is_abs = lower.startswith(("http://", "https://", "ws://", "wss://"))
    if is_abs and provider.adapter_type != "mock":
        trusted_origins: set[tuple[str, str, int]] = set()
        if (provider.base_url or "").strip():
            trusted_origins.add(canonical_http_origin(provider.base_url))
        for ov in parse_endpoint_overrides(getattr(provider, "endpoint_overrides_json", None)).values():
            if ov.lower().startswith(("http://", "https://", "ws://", "wss://")):
                trusted_origins.add(canonical_http_origin(ov))
        target_origin = canonical_http_origin(cleaned)
        if trusted_origins and target_origin not in trusted_origins:
            raise HTTPException(
                status_code=400,
                detail="安全策略拦截：模型级绝对 URL 覆盖必须与归属供应商的 Base URL 或接口覆盖同源；如需跨域名请先在供应商配置中声明",
            )
    adapter = provider_registry.get(provider.adapter_type)
    cap_for_probe = "realtime_ws" if lower.startswith(("ws://", "wss://")) else "chat"
    resolved = adapter.resolve_endpoint(
        provider,
        cap_for_probe,
        upstream_model or "model-check",
        model_override=cleaned,
    )
    await validate_upstream_base_url_async(resolved, provider.adapter_type, allow_ws=True)
    return cleaned


@router.post("/providers", dependencies=[Depends(require_perm("providers:write"))])
async def create_provider(
    body: ProviderCreateRequest,
    request: Request,
    principal: AuthPrincipal = Depends(get_current_principal),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    pname = body.name.strip()
    if not pname:
        raise HTTPException(status_code=400, detail="供应商名称不能为空")
    adapter = provider_registry.get(body.adapter_type)
    base_url = await validate_upstream_base_url_async(
        body.base_url.strip() or adapter.preset.default_base_url, body.adapter_type
    )
    clean_hdrs = _validate_extra_headers(body.extra_headers)
    clean_overrides = await _validate_provider_endpoint_overrides(
        body.endpoint_overrides, base_url=base_url, adapter_type=body.adapter_type
    )

    p = Provider(
        name=pname,
        adapter_type=body.adapter_type,
        base_url=base_url,
        extra_headers_json=json.dumps(clean_hdrs, ensure_ascii=False),
        endpoint_overrides_json=json.dumps(clean_overrides, ensure_ascii=False),
        timeout_sec=body.timeout_sec,
        region_tag=(body.region_tag or "").strip()[:32],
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
                weight=max(1, int(k_in.weight or 1)),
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
    request: Request,
    principal: AuthPrincipal = Depends(get_current_principal),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    p = await _load_provider_full(db, provider_id)
    old_name = p.name
    data = body.model_dump(exclude_none=True)
    if "name" in data and not str(data["name"]).strip():
        raise HTTPException(status_code=400, detail="供应商名称不能为空")
    origin_changed = False
    target_adapter = str(data.get("adapter_type") or p.adapter_type)
    existing_overrides = parse_endpoint_overrides(getattr(p, "endpoint_overrides_json", None))
    trusted_existing_origins: set[tuple[str, str, int]] = set()
    if (p.base_url or "").strip():
        trusted_existing_origins.add(canonical_http_origin(p.base_url))
    for ov in existing_overrides.values():
        if ov.lower().startswith(("http://", "https://", "ws://", "wss://")):
            trusted_existing_origins.add(canonical_http_origin(ov))

    target_base_url = (p.base_url or "").strip()
    if "base_url" in data or "adapter_type" in data:
        from urllib.parse import urlsplit

        target_url = str(data["base_url"]) if "base_url" in data else (p.base_url or "")
        validated_url = await validate_upstream_base_url_async(target_url, target_adapter)
        target_base_url = validated_url
        if "base_url" in data:
            old_p = urlsplit((p.base_url or "").strip())
            new_p = urlsplit(validated_url)
            if old_p.netloc and (old_p.scheme.lower(), old_p.netloc.lower()) != (new_p.scheme.lower(), new_p.netloc.lower()):
                origin_changed = True
            data["base_url"] = validated_url

    if "endpoint_overrides" in data:
        raw_ov = data.pop("endpoint_overrides")
        clean_overrides = await _validate_provider_endpoint_overrides(
            raw_ov, base_url=target_base_url, adapter_type=target_adapter
        )
        if target_adapter != "mock" and trusted_existing_origins:
            for ov_val in clean_overrides.values():
                if ov_val.lower().startswith(("http://", "https://", "ws://", "wss://")):
                    if canonical_http_origin(ov_val) not in trusted_existing_origins:
                        origin_changed = True
                        break
        p.endpoint_overrides_json = json.dumps(clean_overrides, ensure_ascii=False)
    elif "base_url" in data or "adapter_type" in data:
        # Re-validate existing overrides against updated base_url / adapter_type
        if existing_overrides:
            await _validate_provider_endpoint_overrides(
                existing_overrides, base_url=target_base_url, adapter_type=target_adapter
            )

    if "extra_headers" in data:
        p.extra_headers_json = json.dumps(_validate_extra_headers(data.pop("extra_headers")), ensure_ascii=False)
    for field, val in data.items():
        setattr(p, field, val.strip() if isinstance(val, str) else val)
    # Prevent credential exfiltration by clearing stored upstream secrets whenever Base URL host/origin changes
    if origin_changed:
        p.avg_ttft_ms = 0
        for pk in p.api_keys:
            if pk.api_key:
                pk.api_key = ""
            pk.last_health_status = "unknown"
            pk.last_health_latency_ms = 0
            pk.last_checked_at = None
    try:
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise HTTPException(status_code=409, detail="供应商名称重复") from exc
    if origin_changed:
        circuit_breakers.remove_prefix(f"{p.name}::")
        if p.name != old_name:
            circuit_breakers.remove_prefix(f"{old_name}::")
    elif p.name != old_name:
        circuit_breakers.rename_prefix(f"{old_name}::", f"{p.name}::")
    await record_admin_audit(
        db, principal, action="provider.update", resource_type="provider", resource_name=p.name, request=request
    )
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

    # B-02: Settle & refund all unsettled async GatewayTasks for this provider BEFORE deleting it,
    # preventing VirtualKey.reserved_cny from leaking permanently via cascade deletion.
    from app.core.task_service import settle_gateway_task_once
    from app.db.models import GatewayTask

    unsettled_tasks = (
        await db.execute(
            select(GatewayTask).where(
                GatewayTask.provider_id == provider_id,
                GatewayTask.finished_at.is_(None),
            )
        )
    ).scalars().all()
    for t_row in unsettled_tasks:
        await settle_gateway_task_once(
            db,
            t_row,
            "failed",
            {},
            error_msg=f"关联供应商「{pname}」已被删除，任务终止并退还预冻结额度",
        )
    # Detach provider_id on historical rows so FK never cascade-deletes settled task history.
    # Wrap in a savepoint for legacy SQLite DBs whose gateway_tasks.provider_id may still be NOT NULL.
    try:
        async with db.begin_nested():
            await db.execute(
                update(GatewayTask)
                .where(GatewayTask.provider_id == provider_id)
                .values(provider_id=None)
                .execution_options(synchronize_session=False)
            )
    except Exception:
        pass

    await db.delete(p)
    await db.commit()
    circuit_breakers.remove_prefix(f"{pname}::")
    await record_admin_audit(
        db, principal, action="provider.delete", resource_type="provider", resource_name=pname, request=request
    )
    return {"ok": True, "deleted_id": provider_id}


@router.post("/providers/health-check", dependencies=[Depends(require_perm("providers:write"))])
async def probe_all_providers_health(
    provider_id: int | None = Query(default=None),
    all_keys: bool = Query(default=False),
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

    if provider_id is not None and all_keys:
        async def _probe_key(
            p: Provider,
            adapter: Any,
            target_key: ProviderApiKey | None,
        ) -> tuple[bool, int, str, int]:
            t0 = time.monotonic()
            ok, detail, models = await adapter.probe_and_fetch_models(p, target_key)
            latency_ms = max(1, int((time.monotonic() - t0) * 1000))
            return ok, latency_ms, detail, len(models)

        for p in providers:
            adapter = provider_registry.get(p.adapter_type)
            ready_keys = [
                k
                for k in sorted(p.api_keys or [], key=lambda x: (x.priority, x.id))
                if k.enabled and adapter.is_key_ready(p, k)
            ]
            if not ready_keys:
                if adapter.preset.requires_api_key:
                    msg = "未配置有效 API Key，跳过探测"
                    results.append(
                        {
                            "provider_id": p.id,
                            "provider_name": p.name,
                            "key_id": None,
                            "key_label": "-",
                            "ok": False,
                            "latency_ms": 0,
                            "detail": msg,
                            "message": msg,
                            "checked_at": now.isoformat(),
                        }
                    )
                    continue
                target_keys: list[ProviderApiKey | None] = [None]
            else:
                target_keys = list(ready_keys)

            probed_keys = await asyncio.gather(
                *(_probe_key(p, adapter, tk) for tk in target_keys),
                return_exceptions=True,
            )
            ok_latencies: list[int] = []
            for tk, res in zip(target_keys, probed_keys):
                if isinstance(res, Exception):
                    err_msg = f"探测异常: {res}"
                    if tk is not None:
                        tk.last_health_status = "error"
                        tk.last_health_latency_ms = 0
                        tk.last_checked_at = now
                    results.append(
                        {
                            "provider_id": p.id,
                            "provider_name": p.name,
                            "key_id": tk.id if tk is not None else None,
                            "key_label": tk.label if tk is not None else "-",
                            "ok": False,
                            "latency_ms": 0,
                            "detail": err_msg,
                            "message": err_msg,
                            "checked_at": now.isoformat(),
                        }
                    )
                    continue
                ok, latency_ms, detail, model_count = res
                if tk is not None:
                    tk.last_health_status = "ok" if ok else "error"
                    tk.last_health_latency_ms = latency_ms
                    tk.last_checked_at = now
                if ok:
                    healthy_count += 1
                    if latency_ms > 0:
                        ok_latencies.append(latency_ms)
                results.append(
                    {
                        "provider_id": p.id,
                        "provider_name": p.name,
                        "key_id": tk.id if tk is not None else None,
                        "key_label": tk.label if tk is not None else "免Key",
                        "ok": ok,
                        "latency_ms": latency_ms,
                        "model_count": model_count,
                        "detail": detail,
                        "message": detail,
                        "checked_at": now.isoformat(),
                    }
                )
            if ok_latencies:
                p.avg_ttft_ms = int(round(sum(ok_latencies) / len(ok_latencies)))

        await db.commit()
        checked = len(results)
        unhealthy = checked - healthy_count
        return {
            "checked": checked,
            "healthy": healthy_count,
            "unhealthy": unhealthy,
            "checked_count": checked,
            "healthy_count": healthy_count,
            "checked_at": now.isoformat(),
            "results": results,
        }

    async def _probe_one(p: Provider) -> tuple[Provider, ProviderApiKey | None, bool, int, dict[str, Any]]:
        adapter = provider_registry.get(p.adapter_type)
        ready_keys = [k for k in sorted(p.api_keys or [], key=lambda x: (x.priority, x.id)) if k.enabled and adapter.is_key_ready(p, k)]
        if adapter.preset.requires_api_key and not ready_keys:
            return (
                p,
                None,
                False,
                0,
                {
                    "provider_id": p.id,
                    "provider_name": p.name,
                    "key_label": "-",
                    "ok": False,
                    "latency_ms": 0,
                    "detail": "未配置有效 API Key，跳过探测",
                },
            )
        target_key = ready_keys[0] if ready_keys else None
        t0 = time.monotonic()
        ok, detail, models = await adapter.probe_and_fetch_models(p, target_key)
        latency_ms = max(1, int((time.monotonic() - t0) * 1000))
        return (
            p,
            target_key,
            ok,
            latency_ms,
            {
                "provider_id": p.id,
                "provider_name": p.name,
                "key_label": target_key.label if target_key else "免Key",
                "ok": ok,
                "latency_ms": latency_ms,
                "model_count": len(models),
                "detail": detail,
                "checked_at": now.isoformat(),
            },
        )

    probed = await asyncio.gather(*(_probe_one(p) for p in providers), return_exceptions=True)
    for p_orig, res in zip(providers, probed):
        if isinstance(res, Exception):
            results.append(
                {
                    "provider_id": p_orig.id,
                    "provider_name": p_orig.name,
                    "key_label": "-",
                    "ok": False,
                    "latency_ms": 0,
                    "detail": f"探测异常: {res}",
                    "checked_at": now.isoformat(),
                }
            )
            continue
        p, target_key, ok, latency_ms, item = res
        if ok and latency_ms > 0:
            p.avg_ttft_ms = latency_ms
        if target_key is not None:
            target_key.last_health_status = "ok" if ok else "error"
            target_key.last_health_latency_ms = latency_ms
            target_key.last_checked_at = now
        if ok:
            healthy_count += 1
        results.append(item)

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
    adapter = provider_registry.get(p.adapter_type)
    if key_id is not None:
        key_rec = next((k for k in p.api_keys if k.id == key_id), None)
        if key_rec is None:
            raise HTTPException(status_code=404, detail="API Key 不存在")
    else:
        ready_keys = [
            k for k in sorted(p.api_keys or [], key=lambda x: (x.priority, x.id))
            if k.enabled and adapter.is_key_ready(p, k)
        ]
        key_rec = ready_keys[0] if ready_keys else (p.api_keys[0] if p.api_keys else None)
    t0 = time.monotonic()
    ok, detail, models = await adapter.probe_and_fetch_models(p, key_rec)
    latency_ms = max(1, int((time.monotonic() - t0) * 1000))
    if ok:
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


@router.post("/providers/{provider_id}/keys")
async def add_provider_key(
    provider_id: int,
    body: ProviderApiKeyInput,
    request: Request,
    principal: AuthPrincipal = Depends(require_perm("providers:write")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    prov = await _load_provider_full(db, provider_id)
    clean_label = body.label.strip()
    if not clean_label or len(clean_label) > 80:
        raise HTTPException(status_code=400, detail="API Key 标签不能为空且长度不能超过 80 字符")
    k = ProviderApiKey(
        provider_id=provider_id,
        label=clean_label,
        api_key=encrypt_secret(body.api_key),
        priority=body.priority,
        weight=max(1, int(body.weight or 1)),
        enabled=body.enabled,
    )
    db.add(k)
    try:
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise HTTPException(status_code=409, detail=f"该供应商下已存在同名 Key: {clean_label}") from exc
    await record_admin_audit(
        db,
        principal,
        action="provider_key.create",
        resource_type="provider_key",
        resource_name=f"{prov.name}/{clean_label}",
        detail=f"priority={k.priority}, weight={k.weight}, enabled={k.enabled}",
        request=request,
    )
    return _provider_to_dict(await _load_provider_full(db, provider_id))


@router.patch("/providers/{provider_id}/keys/{key_id}")
async def update_provider_key(
    provider_id: int,
    key_id: int,
    body: ProviderApiKeyUpdateRequest,
    request: Request,
    principal: AuthPrincipal = Depends(require_perm("providers:write")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    k = await db.get(ProviderApiKey, key_id)
    if k is None or k.provider_id != provider_id:
        raise HTTPException(status_code=404, detail="API Key 不存在")
    prov = await db.get(Provider, provider_id)
    old_label = k.label
    updates = body.model_dump(exclude_none=True)
    if "label" in updates:
        clean_label = str(updates["label"]).strip()
        if not clean_label or len(clean_label) > 80:
            raise HTTPException(status_code=400, detail="API Key 标签不能为空且长度不能超过 80 字符")
        updates["label"] = clean_label
    key_rotated = "api_key" in updates
    for field, val in updates.items():
        if field == "api_key":
            k.api_key = encrypt_secret(str(val))
        else:
            setattr(k, field, val.strip() if isinstance(val, str) else val)
    if key_rotated:
        k.last_health_status = "unknown"
        k.last_health_latency_ms = 0
        k.last_checked_at = None
    try:
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise HTTPException(status_code=409, detail="Key 标签名重复") from exc
    if prov is not None and k.label != old_label:
        circuit_breakers.rename(
            breaker_key_for_api_key(prov.name, old_label),
            breaker_key_for_api_key(prov.name, k.label),
        )
    if prov is not None and key_rotated:
        circuit_breakers.force_close(breaker_key_for_api_key(prov.name, k.label))
    await record_admin_audit(
        db,
        principal,
        action="provider_key.update",
        resource_type="provider_key",
        resource_name=f"{prov.name if prov else provider_id}/{k.label}",
        detail=f"fields={','.join(sorted(updates.keys()))}",
        request=request,
    )
    return _provider_to_dict(await _load_provider_full(db, provider_id))


@router.delete("/providers/{provider_id}/keys/{key_id}")
async def delete_provider_key(
    provider_id: int,
    key_id: int,
    request: Request,
    principal: AuthPrincipal = Depends(require_perm("providers:write")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    k = await db.get(ProviderApiKey, key_id)
    if k is None or k.provider_id != provider_id:
        raise HTTPException(status_code=404, detail="API Key 不存在")
    prov = await db.get(Provider, provider_id)
    old_label = k.label
    await db.execute(update(ProviderModel).where(ProviderModel.bound_key_id == key_id).values(bound_key_id=None))
    await db.delete(k)
    await db.commit()
    if prov is not None:
        circuit_breakers.remove(breaker_key_for_api_key(prov.name, old_label))
    await record_admin_audit(
        db,
        principal,
        action="provider_key.delete",
        resource_type="provider_key",
        resource_name=f"{prov.name if prov else provider_id}/{old_label}",
        detail=f"deleted key_id={key_id}",
        request=request,
    )
    return _provider_to_dict(await _load_provider_full(db, provider_id))


@router.post("/providers/{provider_id}/keys/{key_id}/circuit")
async def toggle_provider_key_circuit(
    provider_id: int,
    key_id: int,
    request: Request,
    action: str = Query(pattern="^(open|close)$"),
    principal: AuthPrincipal = Depends(require_perm("providers:write")),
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
    await record_admin_audit(
        db,
        principal,
        action=f"provider_key.circuit.{action}",
        resource_type="provider_key",
        resource_name=f"{p.name}/{k.label}",
        detail=f"manual circuit {action}",
        request=request,
    )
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
    elif (
        not getattr(m, "is_always_free", False)
        and m.stop_on_free_exhausted
        and m.free_quota_tokens > 0
        and m.used_free_tokens >= m.free_quota_tokens
    ):
        run_status = "免费额度耗尽"
        routable = False
    elif not adapter.preset.requires_api_key and not p.api_keys:
        run_status = "可调用(免Key)"
        routable = True
    elif bound_k is None and len(ready_keys) > 0:
        run_status = "就绪"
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
    effective_off_peak_mode = m.off_peak_mode or "peak"
    if not off_peak_rules and m.off_peak_enabled:
        off_peak_rules = [{"days": [1, 2, 3, 4, 5, 6, 7], "start": m.off_peak_start, "end": m.off_peak_end}]
        # Legacy off_peak_start/off_peak_end always describes an off-peak window directly (pricing.py:113)
        effective_off_peak_mode = "off_peak"

    model_ep_override = (getattr(m, "upstream_endpoint_override", None) or "").strip()
    return {
        "id": m.id,
        "provider_id": m.provider_id,
        "provider_name": p.name,
        "provider_enabled": p.enabled,
        "adapter_type": p.adapter_type,
        "model_name": m.model_name,
        "upstream_model": m.upstream_model,
        "upstream_endpoint_override": model_ep_override,
        "effective_endpoints": adapter.effective_endpoints_map(p, m.upstream_model, model_ep_override),
        "bound_key_id": m.bound_key_id,
        "bound_key_label": bound_k.label if bound_k else None,
        "bound_key_ready": bound_ready,
        "fallback_to_backup_keys": m.fallback_to_backup_keys,
        "backup_key_count": backup_count,
        "priority": m.priority,
        "traffic_weight": int(getattr(m, "traffic_weight", 0) or 0),
        "ttft_timeout_sec": int(getattr(m, "ttft_timeout_sec", 0) or 0),
        "price_in_per_1m": m.price_in_per_1m,
        "price_out_per_1m": m.price_out_per_1m,
        "price_cache_hit_per_1m": m.price_cache_hit_per_1m,
        "price_cache_write_per_1m": m.price_cache_write_per_1m,
        "discount_rate": m.discount_rate,
        "billing_mode": (getattr(m, "billing_mode", None) or "token"),
        "billing_config": parse_billing_config(getattr(m, "billing_config_json", None)),
        "execution_config": parse_execution_config(getattr(m, "execution_config_json", None)),
        "off_peak_enabled": m.off_peak_enabled,
        "off_peak_mode": effective_off_peak_mode,
        "off_peak_rules": off_peak_rules,
        "off_peak_start": m.off_peak_start,
        "off_peak_end": m.off_peak_end,
        "off_peak_discount": m.off_peak_discount,
        "currently_off_peak": is_model_in_off_peak(m),
        "is_always_free": bool(getattr(m, "is_always_free", False)),
        "free_quota_tokens": m.free_quota_tokens,
        "used_free_tokens": m.used_free_tokens,
        "stop_on_free_exhausted": m.stop_on_free_exhausted,
        "context_length": m.context_length,
        "max_input_tokens": m.max_input_tokens,
        "max_output_tokens": m.max_output_tokens,
        "input_modalities": [x.strip() for x in (m.input_modalities or "text").split(",") if x.strip()],
        "output_modalities": [x.strip() for x in (m.output_modalities or "text").split(",") if x.strip()],
        "capabilities": caps if isinstance(caps, list) else [],
        "sunset_at": m.sunset_at.isoformat() if getattr(m, "sunset_at", None) else None,
        "sunset_notice_hours": int(getattr(m, "sunset_notice_hours", 24) or 24),
        "sunset_notify_channels": (getattr(m, "sunset_notify_channels", None) or "both"),
        "sunset_replacement_model": (getattr(m, "sunset_replacement_model", None) or ""),
        "sunset_note": (getattr(m, "sunset_note", None) or ""),
        "sunset_notified_at": m.sunset_notified_at.isoformat() if getattr(m, "sunset_notified_at", None) else None,
        "sunset_auto_disable": bool(getattr(m, "sunset_auto_disable", False)),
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
        .order_by(desc(ProviderModel.id))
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
    mname = body.model_name.strip()
    if not mname:
        raise HTTPException(status_code=400, detail="对外模型名称不能为空")
    p = await _load_provider_full(db, body.provider_id)
    if body.bound_key_id is not None and not any(k.id == body.bound_key_id for k in p.api_keys):
        raise HTTPException(status_code=400, detail="所绑定的 API Key 不属于该供应商")
    try:
        b_mode, b_cfg = validate_billing_config(body.billing_mode, body.billing_config)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=f"计费规则配置校验失败：{exc}") from exc
    resolved_upstream_model = (body.upstream_model or "").strip() or mname
    clean_ep_override = await _validate_model_endpoint_override(
        body.upstream_endpoint_override, provider=p, upstream_model=resolved_upstream_model
    )
    try:
        clean_exec_cfg = await validate_execution_config_async(
            body.execution_config, provider=p, upstream_model=resolved_upstream_model
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=f"异步执行配置校验失败：{exc}") from exc

    m = ProviderModel(
        provider_id=body.provider_id,
        model_name=mname,
        upstream_model=resolved_upstream_model,
        upstream_endpoint_override=clean_ep_override,
        bound_key_id=body.bound_key_id,
        fallback_to_backup_keys=body.fallback_to_backup_keys,
        priority=body.priority,
        traffic_weight=body.traffic_weight,
        ttft_timeout_sec=body.ttft_timeout_sec,
        price_in_per_1m=0.0 if body.is_always_free else body.price_in_per_1m,
        price_out_per_1m=0.0 if body.is_always_free else body.price_out_per_1m,
        price_cache_hit_per_1m=0.0 if body.is_always_free else body.price_cache_hit_per_1m,
        price_cache_write_per_1m=0.0 if body.is_always_free else body.price_cache_write_per_1m,
        discount_rate=body.discount_rate,
        billing_mode=b_mode,
        billing_config_json=json.dumps(b_cfg, ensure_ascii=False),
        execution_config_json=json.dumps(clean_exec_cfg, ensure_ascii=False),
        off_peak_enabled=False if body.is_always_free else body.off_peak_enabled,
        off_peak_mode=body.off_peak_mode,
        off_peak_rules_json=json.dumps([r.model_dump() for r in body.off_peak_rules], ensure_ascii=False),
        off_peak_start=body.off_peak_rules[0].start if body.off_peak_rules else body.off_peak_start,
        off_peak_end=body.off_peak_rules[0].end if body.off_peak_rules else body.off_peak_end,
        off_peak_discount=body.off_peak_discount,
        is_always_free=body.is_always_free,
        free_quota_tokens=body.free_quota_tokens,
        stop_on_free_exhausted=body.stop_on_free_exhausted,
        context_length=body.context_length,
        max_input_tokens=body.max_input_tokens,
        max_output_tokens=body.max_output_tokens,
        input_modalities=",".join(body.input_modalities),
        output_modalities=",".join(body.output_modalities),
        capabilities_json=json.dumps(body.capabilities, ensure_ascii=False),
        sunset_at=_parse_optional_iso_dt(body.sunset_at),
        sunset_notice_hours=body.sunset_notice_hours,
        sunset_notify_channels=body.sunset_notify_channels,
        sunset_replacement_model=(body.sunset_replacement_model or "").strip(),
        sunset_note=(body.sunset_note or "").strip(),
        sunset_auto_disable=body.sunset_auto_disable,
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


@router.post("/models/batch-status", dependencies=[Depends(require_perm("models:write"))])
async def batch_update_model_status(
    body: ModelBatchStatusRequest,
    request: Request,
    principal: AuthPrincipal = Depends(get_current_principal),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """原子批量启用或停用多个模型，单事务更新并写入 1 条聚合审计日志。"""
    unique_ids = list(dict.fromkeys(body.model_ids))
    rows = (
        await db.execute(
            select(ProviderModel.id, ProviderModel.model_name)
            .where(ProviderModel.id.in_(unique_ids))
            .order_by(ProviderModel.id)
        )
    ).all()
    matched_ids = [int(row[0]) for row in rows]
    matched_names = [str(row[1]) for row in rows]

    if matched_ids:
        await db.execute(
            update(ProviderModel)
            .where(ProviderModel.id.in_(matched_ids))
            .values(enabled=body.enabled)
        )
        summary_names = ", ".join(matched_names[:5]) + (" ..." if len(matched_names) > 5 else "")
        await record_admin_audit(
            db,
            principal,
            action="model.batch_status",
            resource_type="model",
            resource_name=summary_names,
            detail=f"enabled={body.enabled}, count={len(matched_ids)}, ids={matched_ids[:20]}",
            request=request,
        )

    return {
        "ok": True,
        "updated_count": len(matched_ids),
        "enabled": body.enabled,
        "model_ids": matched_ids,
    }


@router.patch("/models/{model_id}", dependencies=[Depends(require_perm("models:write"))])
async def update_managed_model(
    model_id: int,
    body: ModelUpdateRequest,
    request: Request,
    principal: AuthPrincipal = Depends(get_current_principal),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    m = await db.get(ProviderModel, model_id)
    if m is None:
        raise HTTPException(status_code=404, detail="模型不存在")
    if body.model_name is not None and not body.model_name.strip():
        raise HTTPException(status_code=400, detail="对外模型名称不能为空")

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

    if "upstream_endpoint_override" in data or (body.provider_id is not None and body.provider_id != m.provider_id):
        raw_ep_ov = (
            data.pop("upstream_endpoint_override")
            if "upstream_endpoint_override" in data
            else (getattr(m, "upstream_endpoint_override", None) or "")
        )
        next_upstream_model = str(data.get("upstream_model") or m.upstream_model or "").strip()
        m.upstream_endpoint_override = await _validate_model_endpoint_override(
            raw_ep_ov, provider=p, upstream_model=next_upstream_model
        )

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
    if "billing_mode" in data or "billing_config" in data:
        next_mode = data.pop("billing_mode", getattr(m, "billing_mode", "token") or "token")
        next_cfg = data.pop("billing_config", parse_billing_config(getattr(m, "billing_config_json", None)))
        try:
            v_mode, v_cfg = validate_billing_config(next_mode, next_cfg)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=f"计费规则配置校验失败：{exc}") from exc
        m.billing_mode = v_mode
        m.billing_config_json = json.dumps(v_cfg, ensure_ascii=False)

    if "execution_config" in data or (body.provider_id is not None and body.provider_id != m.provider_id):
        raw_exec = (
            data.pop("execution_config")
            if "execution_config" in data
            else parse_execution_config(getattr(m, "execution_config_json", None))
        )
        next_upstream_model = str(data.get("upstream_model") or m.upstream_model or "").strip()
        try:
            v_exec = await validate_execution_config_async(
                raw_exec, provider=p, upstream_model=next_upstream_model
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=f"异步执行配置校验失败：{exc}") from exc
        m.execution_config_json = json.dumps(v_exec, ensure_ascii=False)

    clear_sunset = data.pop("clear_sunset", False)
    if clear_sunset:
        m.sunset_at = None
        m.sunset_notified_at = None
        data.pop("sunset_at", None)
    elif "sunset_at" in data:
        new_sunset = _parse_optional_iso_dt(data.pop("sunset_at"))
        cur_utc = (
            m.sunset_at.replace(tzinfo=timezone.utc)
            if (m.sunset_at is not None and m.sunset_at.tzinfo is None)
            else (m.sunset_at.astimezone(timezone.utc) if m.sunset_at is not None else None)
        )
        new_utc = (
            new_sunset.replace(tzinfo=timezone.utc)
            if (new_sunset is not None and new_sunset.tzinfo is None)
            else (new_sunset.astimezone(timezone.utc) if new_sunset is not None else None)
        )
        if new_utc != cur_utc:
            m.sunset_at = new_sunset
            m.sunset_notified_at = None
    if "sunset_notice_hours" in data and data["sunset_notice_hours"] != m.sunset_notice_hours:
        m.sunset_notified_at = None

    if "upstream_model" in data and not str(data["upstream_model"]).strip():
        raise HTTPException(status_code=400, detail="上游模型标识不能为空")
    for field, val in data.items():
        setattr(m, field, val.strip() if isinstance(val, str) else val)

    try:
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise HTTPException(status_code=409, detail="同一供应商下模型名称重复") from exc

    await record_admin_audit(
        db, principal, action="model.update", resource_type="model", resource_name=m.model_name, detail=f"id={model_id}", request=request
    )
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
                upstream_model=(item.upstream_model or "").strip() or mname,
                bound_key_id=body.bound_key_id,
                fallback_to_backup_keys=body.fallback_to_backup_keys,
                priority=1,
                is_always_free=item.is_always_free,
                price_in_per_1m=0.0 if item.is_always_free else item.price_in_per_1m,
                price_out_per_1m=0.0 if item.is_always_free else item.price_out_per_1m,
                price_cache_hit_per_1m=0.0 if item.is_always_free else item.price_cache_hit_per_1m,
                context_length=item.context_length,
                max_input_tokens=min(item.max_input_tokens, item.context_length)
                if item.max_input_tokens is not None
                else item.context_length,
                max_output_tokens=min(item.max_output_tokens, item.context_length),
                enabled=True,
            )
        )
        created_names.append(mname)

    try:
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise HTTPException(status_code=409, detail="批量导入失败：存在并发重复模型名称") from exc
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
async def list_models_summary(
    principal: AuthPrincipal = Depends(get_current_principal),
    db: AsyncSession = Depends(get_db),
) -> list[dict[str, Any]]:
    if not (principal.has_perm("models:read") or principal.has_perm("tester:use")):
        raise HTTPException(status_code=403, detail="权限不足：需要 models:read 或 tester:use 权限")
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
    return mask_app_key(raw)


def _key_to_dict(
    k: VirtualKey,
    *,
    include_plain: bool = False,
    plain_key: str | None = None,
) -> dict[str, Any]:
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
    masked_val = (getattr(k, "key_masked", "") or "").strip() or _mask_app_key(k.key_value)
    sec_hash = (getattr(k, "secondary_key_hash", "") or "").strip()
    sec_exp = getattr(k, "secondary_key_expires_at", None)
    sec_active = False
    if sec_hash and sec_exp is not None:
        exp_utc = sec_exp.replace(tzinfo=timezone.utc) if sec_exp.tzinfo is None else sec_exp.astimezone(timezone.utc)
        sec_active = exp_utc > datetime.now(timezone.utc)
    data: dict[str, Any] = {
        "id": k.id,
        "key_masked": masked_val,
        "has_secondary_key": sec_active,
        "secondary_key_masked": (getattr(k, "secondary_key_masked", "") or "") if sec_active else "",
        "secondary_key_expires_at": sec_exp.isoformat() if (sec_active and sec_exp is not None) else None,
        "name": k.name,
        "allowed_models": k.allowed_models,
        "allowed_regions": (getattr(k, "allowed_regions", "") or "").strip(),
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
        "reserved_cny": round(float(getattr(k, "reserved_cny", 0.0) or 0.0), 6),
        "soft_budget_pct": int(getattr(k, "soft_budget_pct", 0) or 0),
        "downgrade_model": (getattr(k, "downgrade_model", "") or "").strip(),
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
    if include_plain and plain_key:
        data["plain_key"] = plain_key
        data["key_value"] = plain_key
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
    items = [k for k in all_keys if principal.can_access_app(k)]
    any_reset = False
    for k in items:
        if await _atomic_reset_periodic_budget(db, VirtualKey, k):
            any_reset = True
    if any_reset:
        await db.commit()
    return [_key_to_dict(k, include_plain=False) for k in items]


def _parse_optional_iso_dt(raw: str | None) -> datetime | None:
    if not raw or not raw.strip():
        return None
    s = raw.strip()
    if s.endswith(("Z", "z")):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=f"无效的时间格式（需 ISO-8601）：{raw}") from exc
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _validate_ip_whitelist_spec(raw: str | None) -> str:
    cleaned = (raw or "").strip()
    if not cleaned:
        return ""
    import ipaddress

    for entry in [e.strip() for e in cleaned.replace("\n", ",").split(",") if e.strip()]:
        if entry == "*":
            continue
        try:
            if "/" in entry:
                ipaddress.ip_network(entry, strict=False)
            else:
                ipaddress.ip_address(entry)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=f"IP 白名单格式不合法：{entry}") from exc
    return cleaned


@router.post("/keys")
async def create_key(
    body: VirtualKeyCreateRequest,
    request: Request,
    principal: AuthPrincipal = Depends(require_perm("apps:write")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    app_name = body.name.strip()
    if not app_name:
        raise HTTPException(status_code=400, detail="应用名称不能为空")
    eff_allowed_models = body.allowed_models
    eff_access_mode = body.model_access_mode
    eff_rpm = body.rpm_limit
    eff_tpm = body.tpm_limit
    eff_max_conc = body.max_concurrency
    if not principal.is_super_admin and principal.data_scope != "all":
        if body.budget_cny > 100.0:
            raise HTTPException(
                status_code=403,
                detail="安全策略：非全局管理员新建应用初始预算不可超过 ¥100，如需更高额度请提交自助提额审批单",
            )
        if body.budget_period != "total":
            raise HTTPException(status_code=403, detail="安全策略：非全局管理员新建应用仅支持总限额 (total) 预算模式")
        if body.department and body.department.strip() and body.department.strip() != "默认部门":
            raise HTTPException(status_code=403, detail="安全策略：非全局管理员不可指定其他部门归属")
        if (body.allowed_regions or "").strip() or body.soft_budget_pct > 0 or (body.downgrade_model or "").strip():
            raise HTTPException(status_code=403, detail="安全策略：非全局管理员不可直接配置区域合规或预算软降级策略")
        if principal.user_id is not None:
            owned_cnt = int(
                (
                    await db.scalar(
                        select(func.count(VirtualKey.id)).where(
                            VirtualKey.owner_user_id == principal.user_id,
                            VirtualKey.active.is_(True),
                        )
                    )
                )
                or 0
            )
            if owned_cnt >= 20:
                raise HTTPException(status_code=403, detail="安全策略：单个非全局成员最多可创建 20 个活跃应用")
        # Z4: Force restricted model access & bounded rate/concurrency quotas for non-global creators
        eff_access_mode = "restricted"
        eff_allowed_models = ""
        eff_rpm = body.rpm_limit if 1 <= body.rpm_limit <= 120 else 60
        eff_tpm = body.tpm_limit if 1 <= body.tpm_limit <= 200000 else 100000
        eff_max_conc = body.max_concurrency if 1 <= body.max_concurrency <= 20 else 10
    valid_ip_wl = _validate_ip_whitelist_spec(body.ip_whitelist)
    key_val = f"sk-omni-{secrets.token_hex(6)}"
    stored_val, key_hash, key_masked = make_stored_app_key(key_val)
    k = VirtualKey(
        key_value=stored_val,
        key_hash=key_hash,
        key_masked=key_masked,
        name=app_name,
        allowed_models=eff_allowed_models,
        allowed_regions=(body.allowed_regions or "").strip()[:255],
        model_access_mode=eff_access_mode,
        rpm_limit=eff_rpm,
        tpm_limit=eff_tpm,
        budget_cny=body.budget_cny,
        used_cny=0.0,
        soft_budget_pct=body.soft_budget_pct,
        downgrade_model=(body.downgrade_model or "").strip()[:120],
        budget_period=body.budget_period,
        budget_reset_at=datetime.now(timezone.utc),
        department=(body.department or "默认部门").strip() or "默认部门",
        owner_email=_validate_optional_email(body.owner_email),
        max_concurrency=eff_max_conc,
        expires_at=_parse_optional_iso_dt(body.expires_at),
        ip_whitelist=valid_ip_wl,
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
    return _key_to_dict(await _load_key_full(db, k.id), include_plain=True, plain_key=key_val)


@router.post("/keys/batch-status")
async def batch_update_key_status(
    body: KeyBatchStatusRequest,
    request: Request,
    principal: AuthPrincipal = Depends(require_perm("apps:write")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """原子批量启用或停用多个应用 Key，单事务更新并写入 1 条聚合审计日志。"""
    unique_ids = list(dict.fromkeys(body.key_ids))
    rows = (
        await db.execute(
            select(VirtualKey)
            .where(VirtualKey.id.in_(unique_ids))
            .order_by(VirtualKey.id)
        )
    ).scalars().all()

    is_global = principal.is_super_admin or principal.data_scope == "all"
    eligible_ids: list[int] = []
    eligible_names: list[str] = []
    skipped_count = 0

    for k in rows:
        if not principal.can_access_app(k):
            continue
        if body.active and not is_global and not k.active:
            skipped_count += 1
            continue
        eligible_ids.append(int(k.id))
        eligible_names.append(str(k.name))

    if eligible_ids:
        await db.execute(
            update(VirtualKey)
            .where(VirtualKey.id.in_(eligible_ids))
            .values(active=body.active)
        )
        summary_names = ", ".join(eligible_names[:5]) + (" ..." if len(eligible_names) > 5 else "")
        await record_admin_audit(
            db,
            principal,
            action="key.batch_status",
            resource_type="app",
            resource_name=summary_names,
            detail=f"active={body.active}, count={len(eligible_ids)}, skipped={skipped_count}, ids={eligible_ids[:20]}",
            request=request,
        )

    return {
        "ok": True,
        "updated_count": len(eligible_ids),
        "skipped_count": skipped_count,
        "active": body.active,
        "key_ids": eligible_ids,
    }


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
    if not principal.is_super_admin and principal.data_scope != "all":
        restricted_fields = {
            "budget_cny",
            "budget_period",
            "soft_budget_pct",
            "downgrade_model",
            "allowed_regions",
            "department",
            "rpm_limit",
            "tpm_limit",
            "max_concurrency",
            "model_access_mode",
            "allowed_models",
        }
        attempted = sorted(restricted_fields & set(data.keys()))
        if attempted:
            raise HTTPException(
                status_code=403,
                detail=f"安全策略：普通开发者不可直接修改配额/预算/部门字段（{', '.join(attempted)}），请通过自助审批单提交提额申请",
            )
        # B13: Non-global developers cannot re-enable suspended apps, clear/extend admin-set expiry, or clear/weaken IP whitelist
        if data.get("active") is True and not k.active:
            raise HTTPException(status_code=403, detail="安全策略：应用已被管理员停用，普通开发者不可自行重新启用")
        if data.get("clear_expires_at") and k.expires_at is not None:
            raise HTTPException(status_code=403, detail="安全策略：普通开发者不可清除管理员设置的应用过期时间")
        if "expires_at" in data and k.expires_at is not None:
            req_exp = _parse_optional_iso_dt(data["expires_at"])
            cur_exp = k.expires_at if k.expires_at.tzinfo else k.expires_at.replace(tzinfo=timezone.utc)
            if req_exp is None or req_exp > cur_exp:
                raise HTTPException(status_code=403, detail="安全策略：普通开发者不可延长应用过期时间")
        if "ip_whitelist" in data and (k.ip_whitelist or "").strip():
            if str(data["ip_whitelist"]).strip() != (k.ip_whitelist or "").strip():
                raise HTTPException(
                    status_code=403,
                    detail="安全策略：普通开发者不可修改或放宽管理员已设置的 IP 白名单",
                )
    if "name" in data and not str(data["name"]).strip():
        raise HTTPException(status_code=400, detail="应用名称不能为空")
    if "owner_email" in data:
        data["owner_email"] = _validate_optional_email(str(data["owner_email"]))
    if "ip_whitelist" in data:
        data["ip_whitelist"] = _validate_ip_whitelist_spec(str(data["ip_whitelist"]))
    if "budget_period" in data and data["budget_period"] != k.budget_period:
        k.budget_reset_at = datetime.now(timezone.utc)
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
    if not principal.is_super_admin and principal.data_scope != "all":
        raise HTTPException(
            status_code=403,
            detail="安全策略：非全局管理员不可直接修改应用模型白名单或单模型限流，请通过自助审批单提交申请",
        )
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
    await record_admin_audit(
        db,
        principal,
        action="app.update_grants",
        resource_type="app",
        resource_name=k.name,
        detail=f"mode={body.model_access_mode}, granted={len(granted_names)}",
        request=request,
    )
    return _key_to_dict(await _load_key_full(db, key_id), include_plain=False)


@router.post("/keys/{key_id}/rotate")
async def rotate_key(
    key_id: int,
    request: Request,
    body: RotateKeyRequest | None = None,
    principal: AuthPrincipal = Depends(require_perm("apps:write")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    k = await _load_key_full(db, key_id)
    if not principal.can_access_app(k):
        raise HTTPException(status_code=403, detail="权限不足：当前数据范围仅允许重置自己负责的应用 Key")
    grace_hours = int(body.grace_hours) if body is not None else 0
    old_val = k.key_value
    old_hash = (getattr(k, "key_hash", "") or "").strip() or (
        old_val.split(":", 1)[1] if is_hashed_app_key(old_val) else hash_app_key(old_val)
    )
    old_masked = getattr(k, "key_masked", None) or _mask_app_key(old_val)
    old_audit_keys = {x for x in {old_val, old_masked, mask_app_key(old_val), _mask_app_key(old_val)} if x}
    new_val = f"sk-omni-{secrets.token_hex(6)}"
    stored_val, key_hash, key_masked = make_stored_app_key(new_val)
    k.key_value = stored_val
    k.key_hash = key_hash
    k.key_masked = key_masked
    if grace_hours > 0:
        k.secondary_key_hash = old_hash
        k.secondary_key_masked = old_masked
        k.secondary_key_expires_at = datetime.now(timezone.utc) + timedelta(hours=grace_hours)
    else:
        k.secondary_key_hash = ""
        k.secondary_key_masked = ""
        k.secondary_key_expires_at = None
    overrides = (
        await db.execute(select(KeyPluginOverride).where(KeyPluginOverride.key_value == old_val))
    ).scalars().all()
    for ov in overrides:
        ov.key_value = stored_val
    if old_audit_keys:
        await db.execute(
            update(AuditLog).where(AuditLog.key_value.in_(old_audit_keys)).values(key_value=key_masked)
        )
    await db.commit()
    await plugin_manager.sync_from_db(db)
    await cluster_manager.broadcast_reload("plugins")
    detail_msg = f"平滑轮换应用 Key（旧 Key 宽限期 {grace_hours} 小时）" if grace_hours > 0 else "立即重置应用 App Key"
    await record_admin_audit(
        db, principal, action="app.rotate_key", resource_type="app", resource_name=k.name, detail=detail_msg, request=request
    )
    return _key_to_dict(await _load_key_full(db, key_id), include_plain=True, plain_key=new_val)


@router.post("/keys/{key_id}/revoke-secondary")
async def revoke_secondary_key(
    key_id: int,
    request: Request,
    principal: AuthPrincipal = Depends(require_perm("apps:write")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    k = await _load_key_full(db, key_id)
    if not principal.can_access_app(k):
        raise HTTPException(status_code=403, detail="权限不足：当前数据范围仅允许操作自己负责的应用")
    k.secondary_key_hash = ""
    k.secondary_key_masked = ""
    k.secondary_key_expires_at = None
    await db.commit()
    await record_admin_audit(
        db,
        principal,
        action="app.revoke_secondary_key",
        resource_type="app",
        resource_name=k.name,
        detail="提前吊销宽限期旧 App Key",
        request=request,
    )
    return _key_to_dict(await _load_key_full(db, key_id), include_plain=False)


@router.delete("/keys/{key_id}")
async def delete_key(
    key_id: int,
    request: Request,
    principal: AuthPrincipal = Depends(require_perm("apps:write")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    k = await _load_key_full(db, key_id)
    if not principal.can_access_app(k):
        raise HTTPException(status_code=403, detail="权限不足：当前数据范围仅允许删除自己负责的应用")
    app_name = k.name
    old_val = k.key_value
    from app.db.models import ApprovalRequest, McpServer, RoutingRule

    await db.execute(delete(KeyPluginOverride).where(KeyPluginOverride.key_value == old_val))
    await db.execute(delete(PromptTemplate).where(PromptTemplate.target_scope == f"app:{key_id}"))
    await db.execute(delete(RoutingRule).where(RoutingRule.match_app_id == key_id))
    await db.execute(
        update(ApprovalRequest)
        .where(ApprovalRequest.app_id == key_id, ApprovalRequest.status == "pending")
        .values(status="rejected", review_note="关联应用已删除")
    )
    for u_row in (await db.execute(select(AdminUser))).scalars().all():
        ids = _safe_json_loads(u_row.allowed_app_ids_json, [])
        if isinstance(ids, list) and key_id in ids:
            u_row.allowed_app_ids_json = json.dumps([x for x in ids if x != key_id])
    for m_row in (await db.execute(select(McpServer))).scalars().all():
        ids = _safe_json_loads(m_row.allowed_app_ids_json, [])
        if isinstance(ids, list) and key_id in ids:
            m_row.allowed_app_ids_json = json.dumps([x for x in ids if x != key_id])
    await db.delete(k)
    await db.commit()
    from app.plugins import cost_anomaly_guard_plugin

    cost_anomaly_guard_plugin.unfreeze(key_id)
    await plugin_manager.sync_from_db(db)
    await cluster_manager.broadcast_reload("plugins")
    await record_admin_audit(
        db,
        principal,
        action="app.delete",
        resource_type="app",
        resource_name=app_name,
        detail=f"删除应用 id={key_id}（历史审计日志已脱敏保留）",
        request=request,
    )
    return {"ok": True, "id": key_id, "name": app_name}


@router.post("/keys/{key_id}/reset-budget")
async def reset_app_budget(
    key_id: int,
    request: Request,
    principal: AuthPrincipal = Depends(require_perm("apps:write")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    if not principal.is_super_admin and principal.data_scope != "all":
        raise HTTPException(status_code=403, detail="安全策略：仅全局数据视野管理员可手动清零应用预算消耗")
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


def _to_local_csv_dt(dt: datetime | None, tz_delta: timedelta) -> datetime | None:
    if dt is None:
        return None
    aware = dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)
    return aware.astimezone(timezone(tz_delta))


def _safe_csv_cell(val: Any) -> Any:
    if isinstance(val, str) and val and (val[0] in ("\t", "\r", "\n") or val.lstrip(" \t\r\n")[:1] in ("=", "+", "-", "@")):
        return "'" + val
    return val


async def _visible_key_filters(db: AsyncSession, principal: AuthPrincipal) -> set[str] | None:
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
            allowed.add(_mask_app_key(vk.key_value))
    return allowed


async def _build_audit_log_filters(
    *,
    allowed_keys: set[str] | None,
    q: str = "",
    tag: str = "all",
    status: str = "all",
    status_code: int | None = None,
    task_phase: str = "all",
    model: str = "",
    provider: str = "",
    department: str = "",
    caller_user: str = "",
    plugin: str = "",
    hours: int | None = None,
    start_time: str | None = None,
    end_time: str | None = None,
) -> list[Any]:
    filters: list[Any] = []
    if allowed_keys is not None:
        filters.append(AuditLog.key_value.in_(allowed_keys))
    if tag and tag != "all":
        escaped_tag = tag.strip().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        filters.append(("," + func.coalesce(AuditLog.tags, "") + ",").like(f"%,{escaped_tag},%", escape="\\"))
    if status_code is not None:
        filters.append(AuditLog.status_code == status_code)
    elif status == "ok":
        filters.append(AuditLog.status_code.between(200, 299))
    elif status == "error":
        filters.append(~AuditLog.status_code.between(200, 299))
    task_phase_clean = (task_phase or "all").strip().lower()
    if task_phase_clean == "async":
        filters.append(AuditLog.async_task_id != "")
    elif task_phase_clean == "sync":
        filters.append(or_(AuditLog.async_task_id == "", AuditLog.async_task_id.is_(None)))
    if model.strip():
        filters.append(AuditLog.logical_model == model.strip())
    if provider.strip():
        filters.append(AuditLog.provider_name == provider.strip())
    if department.strip():
        filters.append(AuditLog.department == department.strip())
    if caller_user.strip():
        filters.append(AuditLog.caller_user == caller_user.strip())
    start_dt = _parse_optional_iso_dt(start_time)
    end_dt = _parse_optional_iso_dt(end_time)
    if start_dt is not None or end_dt is not None:
        if start_dt is not None:
            filters.append(AuditLog.created_at >= start_dt)
        if end_dt is not None:
            filters.append(AuditLog.created_at < end_dt)
    elif hours is not None and hours > 0:
        cutoff = datetime.now(timezone.utc) - timedelta(hours=hours)
        filters.append(AuditLog.created_at >= cutoff)
    plugin_clean = plugin.strip()
    q_clean = q.strip()
    if plugin_clean:
        doc_plugin_rids = await log_storage.search_audit_request_ids(plugin_name=plugin_clean, limit=500)
        escaped_p = plugin_clean.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        inline_match = AuditLog.plugin_trace_json.ilike(f'%"{escaped_p}"%', escape="\\")
        if doc_plugin_rids is not None:
            if doc_plugin_rids:
                filters.append(or_(AuditLog.request_id.in_(doc_plugin_rids), inline_match))
            else:
                filters.append(inline_match)
        else:
            filters.append(inline_match)
    if q_clean:
        escaped_q = q_clean.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        like_pat = f"%{escaped_q}%"
        q_clauses: list[Any] = [
            AuditLog.request_id.ilike(like_pat, escape="\\"),
            AuditLog.logical_model.ilike(like_pat, escape="\\"),
            AuditLog.provider_name.ilike(like_pat, escape="\\"),
            AuditLog.key_value.ilike(like_pat, escape="\\"),
            AuditLog.department.ilike(like_pat, escape="\\"),
            AuditLog.caller_user.ilike(like_pat, escape="\\"),
            AuditLog.caller_trace_id.ilike(like_pat, escape="\\"),
            AuditLog.cost_tags.ilike(like_pat, escape="\\"),
            AuditLog.prompt_preview.ilike(like_pat, escape="\\"),
            AuditLog.async_task_id.ilike(like_pat, escape="\\"),
        ]
        doc_q_rids = await log_storage.search_audit_request_ids(query=q_clean, limit=200)
        if doc_q_rids:
            q_clauses.append(AuditLog.request_id.in_(doc_q_rids))
        filters.append(or_(*q_clauses))
    return filters


def _serialize_audit_log_row(row: AuditLog, trace_map: dict[str, list[dict[str, Any]]]) -> dict[str, Any]:
    return {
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
        "cached_tokens": int(getattr(row, "cached_tokens", 0) or 0),
        "cache_write_tokens": int(getattr(row, "cache_write_tokens", 0) or 0),
        "free_tokens_consumed": int(getattr(row, "free_tokens_consumed", 0) or 0),
        "cost_cny": round(row.cost_cny, 6),
        "department": getattr(row, "department", "") or "默认部门",
        "caller_user": getattr(row, "caller_user", "") or "",
        "caller_trace_id": getattr(row, "caller_trace_id", "") or "",
        "cost_tags": [t for t in (getattr(row, "cost_tags", "") or "").split(",") if t],
        "prompt_preview": row.prompt_preview,
        "payload_uri": getattr(row, "payload_uri", "") or "",
        "trace_ref": getattr(row, "trace_ref", "") or "",
        "async_task_id": getattr(row, "async_task_id", "") or "",
        "task_phase": getattr(row, "task_phase", "sync") or "sync",
        "plugin_trace": trace_map.get(row.request_id, []),
        "created_at": row.created_at.isoformat() if row.created_at else None,
    }


@router.get("/logs/export")
async def export_audit_logs(
    format: str = Query(default="csv"),  # csv | json
    tag: str = Query(default="all"),
    status: str = Query(default="all"),  # all | ok | error
    status_code: int | None = Query(default=None, ge=100, le=599),
    task_phase: str = Query(default="all"),  # all | async | sync
    q: str = Query(default=""),
    model: str = Query(default=""),
    provider: str = Query(default=""),
    department: str = Query(default=""),
    caller_user: str = Query(default=""),
    plugin: str = Query(default=""),
    hours: int | None = Query(default=None, ge=1, le=720),
    start_time: str | None = Query(default=None),
    end_time: str | None = Query(default=None),
    max_rows: int = Query(default=2000, ge=1, le=5000),
    principal: AuthPrincipal = Depends(require_perm("logs:read")),
    db: AsyncSession = Depends(get_db),
) -> Response:
    _parse_optional_iso_dt(start_time)
    _parse_optional_iso_dt(end_time)
    allowed_keys = await _visible_key_filters(db, principal)
    if allowed_keys is not None and not allowed_keys:
        rows: list[AuditLog] = []
    else:
        filters = await _build_audit_log_filters(
            allowed_keys=allowed_keys,
            q=q,
            tag=tag,
            status=status,
            status_code=status_code,
            task_phase=task_phase,
            model=model,
            provider=provider,
            department=department,
            caller_user=caller_user,
            plugin=plugin,
            hours=hours,
            start_time=start_time,
            end_time=end_time,
        )
        stmt = select(AuditLog).where(*filters).order_by(desc(AuditLog.id)).limit(max_rows + 1)
        rows = list((await db.execute(stmt)).scalars().all())

    truncated = len(rows) > max_rows
    if truncated:
        rows = rows[:max_rows]

    fmt = (format or "csv").strip().lower()
    if fmt == "json":
        trace_map = await log_storage.load_audit_traces(rows) if rows else {}
        items = [_serialize_audit_log_row(row, trace_map) for row in rows]
        json_bytes = json.dumps(items, ensure_ascii=False, indent=2).encode("utf-8")
        return Response(
            content=json_bytes,
            media_type="application/json; charset=utf-8",
            headers={
                "Content-Disposition": 'attachment; filename="omnigate-audit-logs.json"',
                "X-OmniGate-Truncated": "true" if truncated else "false",
            },
        )

    tz_offset_h = int(settings.omnigate_timezone_offset_hours)
    tz_label = f"UTC{tz_offset_h:+d}"
    tz_delta = timedelta(hours=tz_offset_h)
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(
        [
            f"时间({tz_label})",
            "Request ID",
            "HTTP 状态",
            "任务阶段",
            "异步任务 ID",
            "应用 Key(脱敏)",
            "部门(成本中心)",
            "调用用户",
            "业务 Trace ID",
            "对外模型",
            "命中供应商",
            "API Key 标签",
            "首字延迟(ms)",
            "总耗时(ms)",
            "输入 Tokens",
            "输出 Tokens",
            "缓存命中 Tokens",
            "缓存写入 Tokens",
            "免费额度抵扣 Tokens",
            "费用(CNY)",
            "标签",
            "成本标签",
            "Prompt 摘要",
        ]
    )
    for r in rows:
        local_dt = _to_local_csv_dt(r.created_at, tz_delta)
        writer.writerow(
            [
                local_dt.strftime("%Y-%m-%d %H:%M:%S") if local_dt else "",
                _safe_csv_cell(r.request_id),
                r.status_code,
                _safe_csv_cell(getattr(r, "task_phase", "sync") or "sync"),
                _safe_csv_cell(getattr(r, "async_task_id", "") or ""),
                _safe_csv_cell(_mask_app_key(r.key_value)),
                _safe_csv_cell(getattr(r, "department", "") or "默认部门"),
                _safe_csv_cell(getattr(r, "caller_user", "") or ""),
                _safe_csv_cell(getattr(r, "caller_trace_id", "") or ""),
                _safe_csv_cell(r.logical_model),
                _safe_csv_cell(r.provider_name),
                _safe_csv_cell(r.provider_key_label),
                r.ttft_ms,
                r.total_ms,
                r.prompt_tokens,
                r.completion_tokens,
                int(getattr(r, "cached_tokens", 0) or 0),
                int(getattr(r, "cache_write_tokens", 0) or 0),
                int(getattr(r, "free_tokens_consumed", 0) or 0),
                f"{float(r.cost_cny or 0.0):.6f}",
                _safe_csv_cell(r.tags),
                _safe_csv_cell(getattr(r, "cost_tags", "") or ""),
                _safe_csv_cell(r.prompt_preview),
            ]
        )

    csv_bytes = ("\ufeff" + buf.getvalue()).encode("utf-8")
    return Response(
        content=csv_bytes,
        media_type="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": 'attachment; filename="omnigate-audit-logs.csv"',
            "X-OmniGate-Truncated": "true" if truncated else "false",
        },
    )


@router.get("/logs")
async def list_logs(
    tag: str = Query(default="all"),
    status: str = Query(default="all"),  # all | ok | error
    status_code: int | None = Query(default=None, ge=100, le=599),
    task_phase: str = Query(default="all"),  # all | async | sync
    q: str = Query(default=""),
    model: str = Query(default=""),
    provider: str = Query(default=""),
    department: str = Query(default=""),
    caller_user: str = Query(default=""),
    plugin: str = Query(default=""),
    hours: int | None = Query(default=None, ge=1, le=720),
    start_time: str | None = Query(default=None),
    end_time: str | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    paginated: bool = Query(default=False),
    principal: AuthPrincipal = Depends(require_perm("logs:read")),
    db: AsyncSession = Depends(get_db),
) -> Any:
    _parse_optional_iso_dt(start_time)
    _parse_optional_iso_dt(end_time)
    allowed_keys = await _visible_key_filters(db, principal)
    if allowed_keys is not None and not allowed_keys:
        return {"items": [], "total": 0, "limit": limit, "offset": offset} if paginated else []

    filters = await _build_audit_log_filters(
        allowed_keys=allowed_keys,
        q=q,
        tag=tag,
        status=status,
        status_code=status_code,
        task_phase=task_phase,
        model=model,
        provider=provider,
        department=department,
        caller_user=caller_user,
        plugin=plugin,
        hours=hours,
        start_time=start_time,
        end_time=end_time,
    )

    stmt = select(AuditLog).where(*filters).order_by(desc(AuditLog.id)).offset(offset).limit(limit)
    rows = (await db.execute(stmt)).scalars().all()
    trace_map = await log_storage.load_audit_traces(rows)
    items = [_serialize_audit_log_row(row, trace_map) for row in rows]
    if not paginated:
        return items
    total = (await db.scalar(select(func.count(AuditLog.id)).where(*filters))) or 0
    return {"items": items, "total": int(total), "limit": limit, "offset": offset}


def _compute_timeseries_bucket_bounds(
    raw_bucket: str,
    *,
    is_daily: bool,
    tz_offset_h: int,
) -> tuple[str | None, str | None]:
    if not raw_bucket:
        return None, None
    fmt = "%Y-%m-%d" if is_daily else "%Y-%m-%d %H:%M"
    try:
        local_dt = datetime.strptime(raw_bucket, fmt)
    except ValueError:
        return None, None
    local_tz = timezone(timedelta(hours=tz_offset_h))
    start_utc = local_dt.replace(tzinfo=local_tz).astimezone(timezone.utc)
    end_utc = start_utc + (timedelta(days=1) if is_daily else timedelta(hours=1))
    return start_utc.isoformat(), end_utc.isoformat()


@router.get("/stats")
async def get_stats(
    days: int | None = Query(default=None, ge=1, le=365),
    hours: int | None = Query(default=None, ge=1, le=720),
    time_range: str | None = Query(default=None, alias="range"),
    principal: AuthPrincipal = Depends(require_perm("overview:read")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    if hours is None and days is None and time_range:
        m_range = re.fullmatch(r"(\d+)([hdHD])", time_range.strip())
        if m_range:
            val = int(m_range.group(1))
            unit = m_range.group(2).lower()
            if unit == "h" and 1 <= val <= 720:
                hours = val
            elif unit == "d" and 1 <= val <= 365:
                days = val
    allowed_keys = await _visible_key_filters(db, principal)
    if hours:
        since = datetime.now(timezone.utc) - timedelta(hours=hours)
    elif days:
        since = datetime.now(timezone.utc) - timedelta(days=days)
    else:
        since = None
    tz_offset_h = int(settings.omnigate_timezone_offset_hours)
    is_daily = bool(days is not None and days > 2)
    if allowed_keys is not None and not allowed_keys:
        return {
            "total_requests": 0,
            "ok_requests": 0,
            "success_rate": 100.0,
            "cache_hits": 0,
            "cache_hit_rate": 0.0,
            "fallback_count": 0,
            "pii_count": 0,
            "blocked_count": 0,
            "total_cost_cny": 0.0,
            "total_prompt_tokens": 0,
            "total_completion_tokens": 0,
            "total_cached_tokens": 0,
            "total_free_tokens_consumed": 0,
            "total_tokens": 0,
            "timeseries_granularity": "day" if is_daily else "hour",
            "timezone_offset_hours": tz_offset_h,
            "avg_ttft_ms": 0,
            "active_concurrency": 0,
            "by_provider": [],
            "by_model": [],
            "by_department": [],
            "provider_health": [],
            "timeseries": [],
            "latency_percentiles": {
                "p50_ttft_ms": 0,
                "p95_ttft_ms": 0,
                "p99_ttft_ms": 0,
                "avg_tps": 0.0,
                "sample_count": 0,
                "by_model": [],
            },
            "error_breakdown": [],
        }
    base_filters: list[Any] = [AuditLog.created_at >= since] if since is not None else []
    if allowed_keys is not None:
        base_filters.append(AuditLog.key_value.in_(allowed_keys))

    tags_padded = "," + func.coalesce(AuditLog.tags, "") + ","
    total_reqs = (await db.scalar(select(func.count(AuditLog.id)).where(*base_filters))) or 0
    ok_reqs = (
        await db.scalar(select(func.count(AuditLog.id)).where(*base_filters, AuditLog.status_code.between(200, 299)))
    ) or 0
    cache_hits = (await db.scalar(select(func.count(AuditLog.id)).where(*base_filters, tags_padded.like("%,cache,%")))) or 0
    fallback_count = (await db.scalar(select(func.count(AuditLog.id)).where(*base_filters, tags_padded.like("%,fallback,%")))) or 0
    pii_count = (await db.scalar(select(func.count(AuditLog.id)).where(*base_filters, tags_padded.like("%,pii,%")))) or 0
    blocked_count = (await db.scalar(select(func.count(AuditLog.id)).where(*base_filters, tags_padded.like("%,blocked,%")))) or 0
    total_cost = (await db.scalar(select(func.coalesce(func.sum(AuditLog.cost_cny), 0.0)).where(*base_filters))) or 0.0
    total_prompt_tokens = (
        await db.scalar(select(func.coalesce(func.sum(AuditLog.prompt_tokens), 0)).where(*base_filters))
    ) or 0
    total_completion_tokens = (
        await db.scalar(select(func.coalesce(func.sum(AuditLog.completion_tokens), 0)).where(*base_filters))
    ) or 0
    total_cached_tokens = (
        await db.scalar(select(func.coalesce(func.sum(AuditLog.cached_tokens), 0)).where(*base_filters))
    ) or 0
    total_free_tokens_consumed = (
        await db.scalar(select(func.coalesce(func.sum(AuditLog.free_tokens_consumed), 0)).where(*base_filters))
    ) or 0
    total_tokens = int(total_prompt_tokens) + int(total_completion_tokens)
    avg_ttft = (
        await db.scalar(
            select(func.coalesce(func.avg(AuditLog.ttft_ms), 0.0)).where(
                *base_filters, AuditLog.status_code.between(200, 299)
            )
        )
    ) or 0.0

    pv_rows = await db.execute(
        select(
            AuditLog.provider_name,
            AuditLog.provider_key_label,
            func.count(AuditLog.id),
            func.coalesce(func.sum(AuditLog.cost_cny), 0.0),
            func.coalesce(func.sum(AuditLog.prompt_tokens), 0),
            func.coalesce(func.sum(AuditLog.completion_tokens), 0),
        )
        .where(*base_filters)
        .group_by(AuditLog.provider_name, AuditLog.provider_key_label)
    )
    by_provider = [
        {
            "provider": f"{r[0]} [{r[1]}]" if r[1] else r[0],
            "requests": int(r[2]),
            "cost_cny": round(float(r[3]), 6),
            "prompt_tokens": int(r[4]),
            "completion_tokens": int(r[5]),
            "tokens": int(r[4]) + int(r[5]),
        }
        for r in pv_rows.all()
    ]

    model_rows = await db.execute(
        select(
            AuditLog.logical_model,
            func.count(AuditLog.id),
            func.coalesce(func.sum(AuditLog.prompt_tokens + AuditLog.completion_tokens), 0),
            func.coalesce(func.sum(AuditLog.cost_cny), 0.0),
            func.coalesce(func.sum(AuditLog.prompt_tokens), 0),
            func.coalesce(func.sum(AuditLog.completion_tokens), 0),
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
            "prompt_tokens": int(r[4]),
            "completion_tokens": int(r[5]),
            "cost_cny": round(float(r[3]), 6),
        }
        for r in model_rows.all()
    ]

    # SQL-aggregated timeseries in configured display timezone (avoids 300-row cap distortion
    # and never loads heavy plugin_trace_json blobs into Python memory).
    tz_offset_h = int(settings.omnigate_timezone_offset_hours)
    is_daily = bool(days is not None and days > 2)
    db_url_low = settings.omnigate_database_url.lower()
    is_sqlite = db_url_low.startswith("sqlite")
    is_mysql = db_url_low.startswith(("mysql", "mariadb"))
    if is_sqlite:
        tz_mod = f"{tz_offset_h:+d} hours"
        sql_fmt = "%Y-%m-%d" if is_daily else "%Y-%m-%d %H:00"
        bucket_expr = func.strftime(sql_fmt, func.datetime(AuditLog.created_at, tz_mod))
    elif is_mysql:
        mysql_fmt = "%Y-%m-%d" if is_daily else "%Y-%m-%d %H:00"
        bucket_expr = func.date_format(
            func.date_add(AuditLog.created_at, text(f"INTERVAL {tz_offset_h} HOUR")),
            mysql_fmt,
        )
    else:
        pg_fmt = "YYYY-MM-DD" if is_daily else "YYYY-MM-DD HH24:00"
        bucket_expr = func.to_char(
            AuditLog.created_at.op("AT TIME ZONE")("UTC") + text(f"interval '{tz_offset_h} hours'"),
            pg_fmt,
        )

    ts_limit = min(int(days or 14), 90) if is_daily else min(int(hours or (days * 24 if days else 24)), 72)
    ts_rows = (
        await db.execute(
            select(
                bucket_expr.label("bucket"),
                func.count(AuditLog.id),
                func.coalesce(func.sum(case((~AuditLog.status_code.between(200, 299), 1), else_=0)), 0),
                func.coalesce(func.sum(case((AuditLog.status_code.between(200, 299), 1), else_=0)), 0),
                func.coalesce(func.sum(case((AuditLog.status_code.between(200, 299), AuditLog.ttft_ms), else_=0)), 0),
                func.coalesce(func.sum(AuditLog.cost_cny), 0.0),
                func.coalesce(func.sum(AuditLog.prompt_tokens), 0),
                func.coalesce(func.sum(AuditLog.completion_tokens), 0),
            )
            .where(*base_filters, AuditLog.created_at.is_not(None))
            .group_by(bucket_expr)
            .order_by(desc(bucket_expr))
            .limit(ts_limit)
        )
    ).all()

    timeseries = []
    for r in reversed(ts_rows):
        raw_bucket = str(r[0] or "")
        label = raw_bucket[5:] if len(raw_bucket) >= 10 else (raw_bucket or "未知时段")
        bucket_start, bucket_end = _compute_timeseries_bucket_bounds(
            raw_bucket,
            is_daily=is_daily,
            tz_offset_h=tz_offset_h,
        )
        ok_cnt = int(r[3] or 0)
        ttft_sum = int(r[4] or 0)
        p_tok = int(r[6] or 0)
        c_tok = int(r[7] or 0)
        timeseries.append(
            {
                "label": label,
                "bucket_start": bucket_start,
                "bucket_end": bucket_end,
                "requests": int(r[1] or 0),
                "errors": int(r[2] or 0),
                "avg_ttft_ms": int(ttft_sum / ok_cnt) if ok_cnt else 0,
                "cost_cny": round(float(r[5] or 0.0), 6),
                "prompt_tokens": p_tok,
                "completion_tokens": c_tok,
                "tokens": p_tok + c_tok,
            }
        )

    dept_rows = await db.execute(
        select(
            AuditLog.department,
            func.count(AuditLog.id),
            func.coalesce(func.sum(AuditLog.prompt_tokens + AuditLog.completion_tokens), 0),
            func.coalesce(func.sum(AuditLog.cost_cny), 0.0),
            func.coalesce(func.sum(AuditLog.prompt_tokens), 0),
            func.coalesce(func.sum(AuditLog.completion_tokens), 0),
        )
        .where(*base_filters)
        .group_by(AuditLog.department)
        .order_by(desc(func.coalesce(func.sum(AuditLog.cost_cny), 0.0)), desc(func.count(AuditLog.id)))
    )
    dept_agg: dict[str, dict[str, Any]] = {}
    for r in dept_rows.all():
        dname = (r[0] or "").strip() or "默认部门"
        cur = dept_agg.get(dname)
        if cur is None:
            dept_agg[dname] = {
                "department": dname,
                "requests": int(r[1]),
                "tokens": int(r[2]),
                "prompt_tokens": int(r[4]),
                "completion_tokens": int(r[5]),
                "cost_cny": float(r[3]),
            }
        else:
            cur["requests"] += int(r[1])
            cur["tokens"] += int(r[2])
            cur["prompt_tokens"] += int(r[4])
            cur["completion_tokens"] += int(r[5])
            cur["cost_cny"] += float(r[3])
    by_department = [
        {**item, "cost_cny": round(float(item["cost_cny"]), 6)}
        for item in sorted(dept_agg.values(), key=lambda x: (x["cost_cny"], x["requests"]), reverse=True)
    ]

    # Active provider health matrix snapshot (#7) — only expose to roles with providers:read
    provider_health = []
    if principal.has_perm("providers:read"):
        enabled_providers = (
            await db.execute(
                select(Provider)
                .options(selectinload(Provider.api_keys))
                .where(Provider.enabled.is_(True))
                .order_by(Provider.id)
            )
        ).scalars().all()
        for p in enabled_providers:
            enabled_keys = [k for k in (p.api_keys or []) if k.enabled]
            key_pool = enabled_keys if enabled_keys else list(p.api_keys or [])
            primary_k = sorted(key_pool, key=lambda x: (x.priority, x.id))[0] if key_pool else None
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

    conc_snap = concurrency_limiter.snapshot()
    if principal.is_super_admin or principal.data_scope == "all":
        active_conc = sum(conc_snap.values())
    else:
        own_vks = (await db.execute(select(VirtualKey))).scalars().all()
        own_ids = {vk.id for vk in own_vks if principal.can_access_app(vk)}
        active_conc = sum(cnt for aid, cnt in conc_snap.items() if aid in own_ids)

    # R10 / B12: Latency Percentiles (P50/P95/P99 TTFT), Generation Speed (tok/s) & Error Root-Cause Distribution
    def _calc_percentile(sorted_vals: list[int], pct: float) -> int:
        if not sorted_vals:
            return 0
        idx = math.ceil(len(sorted_vals) * pct) - 1
        return int(sorted_vals[max(0, min(len(sorted_vals) - 1, idx))])

    lat_rows = (
        await db.execute(
            select(
                AuditLog.logical_model,
                AuditLog.ttft_ms,
                AuditLog.total_ms,
                AuditLog.completion_tokens,
            )
            .where(
                *base_filters,
                AuditLog.status_code.between(200, 299),
                AuditLog.ttft_ms > 0,
                ~tags_padded.like("%,cache,%"),
                ~tags_padded.like("%,mcp,%"),
                ~tags_padded.like("%,embeddings,%"),
            )
            .order_by(desc(AuditLog.id))
            .limit(5000)
        )
    ).all()
    all_ttfts: list[int] = []
    all_tps: list[float] = []
    model_lat_map: dict[str, dict[str, list[Any]]] = {}
    for m_name, ttft_v, total_v, comp_v in lat_rows:
        t_ms = max(1, int(ttft_v or 0))
        tot_ms = max(t_ms, int(total_v or 0))
        c_tok = max(0, int(comp_v or 0))
        all_ttfts.append(t_ms)
        # B12: For non-streaming requests ttft_ms ≈ total_ms (delta < 50ms); use total_ms to avoid 1000x inflated tok/s
        delta_ms = tot_ms - t_ms
        eff_gen_ms = delta_ms if delta_ms >= 50 else tot_ms
        tps_val = (c_tok / (eff_gen_ms / 1000.0)) if (c_tok > 0 and eff_gen_ms > 0) else 0.0
        if tps_val > 0:
            all_tps.append(tps_val)
        mk = (m_name or "unknown").strip() or "unknown"
        bucket_m = model_lat_map.setdefault(mk, {"ttfts": [], "tps": []})
        bucket_m["ttfts"].append(t_ms)
        if tps_val > 0:
            bucket_m["tps"].append(tps_val)

    all_ttfts.sort()
    lat_by_model: list[dict[str, Any]] = []
    for mk, data_m in sorted(model_lat_map.items(), key=lambda kv: len(kv[1]["ttfts"]), reverse=True)[:8]:
        s_t = sorted(data_m["ttfts"])
        m_tps = data_m["tps"]
        lat_by_model.append(
            {
                "model": mk,
                "count": len(s_t),
                "p50_ttft_ms": _calc_percentile(s_t, 0.50),
                "p95_ttft_ms": _calc_percentile(s_t, 0.95),
                "p99_ttft_ms": _calc_percentile(s_t, 0.99),
                "avg_tps": round(sum(m_tps) / len(m_tps), 1) if m_tps else 0.0,
            }
        )
    latency_percentiles = {
        "p50_ttft_ms": _calc_percentile(all_ttfts, 0.50),
        "p95_ttft_ms": _calc_percentile(all_ttfts, 0.95),
        "p99_ttft_ms": _calc_percentile(all_ttfts, 0.99),
        "avg_tps": round(sum(all_tps) / len(all_tps), 1) if all_tps else 0.0,
        "sample_count": len(all_ttfts),
        "by_model": lat_by_model,
    }

    _ERR_LABELS = {
        400: "参数或内容校验拒绝 (400)",
        401: "鉴权失败 / Key 过期 (401)",
        402: "应用或部门预算耗尽 (402)",
        403: "模型/IP/区域合规拦截 (403)",
        404: "模型不存在或未启用 (404)",
        429: "限流 / 并发 / Agent 防死循环 (429)",
        500: "网关内部异常 (500)",
        502: "上游响应异常 (502)",
        503: "上游熔断或通道不可用 (503)",
        504: "上游或首字响应超时 (504)",
    }
    err_rows = (
        await db.execute(
            select(AuditLog.status_code, func.count(AuditLog.id))
            .where(*base_filters, ~AuditLog.status_code.between(200, 299))
            .group_by(AuditLog.status_code)
            .order_by(desc(func.count(AuditLog.id)))
            .limit(8)
        )
    ).all()
    total_err_cnt = sum(int(r[1] or 0) for r in err_rows)
    error_breakdown = [
        {
            "status_code": int(r[0]),
            "category": _ERR_LABELS.get(int(r[0]), f"异常状态码 ({int(r[0])})"),
            "count": int(r[1]),
            "share_pct": round((int(r[1]) / total_err_cnt) * 100, 1) if total_err_cnt else 0.0,
        }
        for r in err_rows
    ]

    return {
        "total_requests": int(total_reqs),
        "ok_requests": int(ok_reqs),
        "success_rate": round((ok_reqs / total_reqs) * 100, 2) if total_reqs else 100.0,
        "cache_hits": int(cache_hits),
        "cache_hit_rate": round((cache_hits / total_reqs) * 100, 2) if total_reqs else 0.0,
        "fallback_count": int(fallback_count),
        "pii_count": int(pii_count),
        "blocked_count": int(blocked_count),
        "total_cost_cny": round(float(total_cost), 6),
        "total_prompt_tokens": int(total_prompt_tokens),
        "total_completion_tokens": int(total_completion_tokens),
        "total_cached_tokens": int(total_cached_tokens),
        "total_free_tokens_consumed": int(total_free_tokens_consumed),
        "total_tokens": total_tokens,
        "timeseries_granularity": "day" if is_daily else "hour",
        "timezone_offset_hours": tz_offset_h,
        "avg_ttft_ms": int(avg_ttft),
        "active_concurrency": active_conc,
        "by_provider": by_provider,
        "by_model": by_model,
        "by_department": by_department,
        "provider_health": provider_health,
        "timeseries": timeseries,
        "latency_percentiles": latency_percentiles,
        "error_breakdown": error_breakdown,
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


def _mask_webhook_url(url: str) -> str:
    if not url:
        return ""
    if len(url) <= 28:
        return url[:12] + "••••"
    return url[:24] + "••••" + url[-4:]


def _alert_to_dict(a: AlertWebhook, *, mask_url: bool = False) -> dict[str, Any]:
    return {
        "id": a.id,
        "name": a.name,
        "channel_type": a.channel_type,
        "webhook_url": _mask_webhook_url(a.webhook_url) if mask_url else a.webhook_url,
        "enabled": a.enabled,
        "on_budget_warn": a.on_budget_warn,
        "on_budget_exhausted": a.on_budget_exhausted,
        "on_circuit_open": a.on_circuit_open,
        "on_security_block": a.on_security_block,
        "cooldown_seconds": a.cooldown_seconds,
        "last_triggered_at": a.last_triggered_at.isoformat() if a.last_triggered_at else None,
        "created_at": a.created_at.isoformat() if a.created_at else None,
    }


@router.get("/alerts")
async def list_alerts(
    principal: AuthPrincipal = Depends(require_perm("overview:read")),
    db: AsyncSession = Depends(get_db),
) -> list[dict[str, Any]]:
    # B13: Alert webhooks are global platform channels; do not expose to data_scope='own' roles
    if not principal.is_super_admin and principal.data_scope != "all":
        return []
    rows = (await db.execute(select(AlertWebhook).order_by(desc(AlertWebhook.id)))).scalars().all()
    can_write = principal.has_perm("alerts:write")
    return [_alert_to_dict(a, mask_url=not can_write) for a in rows]


@router.post("/alerts")
async def create_alert(
    body: AlertWebhookCreateRequest,
    request: Request,
    principal: AuthPrincipal = Depends(require_perm("alerts:write")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    if not principal.is_super_admin and principal.data_scope != "all":
        raise HTTPException(status_code=403, detail="权限不足：仅全局数据视野管理员可管理全平台告警通道")
    if body.channel_type not in {"feishu", "dingtalk", "wecom", "generic"}:
        raise HTTPException(status_code=400, detail="不支持的告警通道类型")
    validated_url = await validate_upstream_base_url_async(body.webhook_url, "custom_openai")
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
    await cluster_manager.broadcast_reload("alerts")
    await record_admin_audit(
        db, principal, action="alert.create", resource_type="alert", resource_name=a.name, detail=f"channel={a.channel_type}", request=request
    )
    return _alert_to_dict(a)


@router.patch("/alerts/{alert_id}")
async def update_alert(
    alert_id: int,
    body: AlertWebhookUpdateRequest,
    request: Request,
    principal: AuthPrincipal = Depends(require_perm("alerts:write")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    if not principal.is_super_admin and principal.data_scope != "all":
        raise HTTPException(status_code=403, detail="权限不足：仅全局数据视野管理员可修改全平台告警通道")
    a = await db.get(AlertWebhook, alert_id)
    if a is None:
        raise HTTPException(status_code=404, detail="告警通道不存在")
    data = body.model_dump(exclude_none=True)
    if "channel_type" in data and data["channel_type"] not in {"feishu", "dingtalk", "wecom", "generic"}:
        raise HTTPException(status_code=400, detail="不支持的告警通道类型")
    if "webhook_url" in data:
        validated_url = await validate_upstream_base_url_async(str(data["webhook_url"]), "custom_openai")
        if not validated_url:
            raise HTTPException(status_code=400, detail="Webhook URL 不能为空")
        data["webhook_url"] = validated_url
    if "cooldown_seconds" in data:
        data["cooldown_seconds"] = max(10, min(86400, int(data["cooldown_seconds"])))
    for field, val in data.items():
        setattr(a, field, val.strip() if isinstance(val, str) else val)
    await db.commit()
    await db.refresh(a)
    await alert_dispatcher.sync_enabled_count(db)
    await cluster_manager.broadcast_reload("alerts")
    await record_admin_audit(
        db, principal, action="alert.update", resource_type="alert", resource_name=a.name, detail=f"enabled={a.enabled}", request=request
    )
    return _alert_to_dict(a)


@router.delete("/alerts/{alert_id}")
async def delete_alert(
    alert_id: int,
    request: Request,
    principal: AuthPrincipal = Depends(require_perm("alerts:write")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    if not principal.is_super_admin and principal.data_scope != "all":
        raise HTTPException(status_code=403, detail="权限不足：仅全局数据视野管理员可删除全平台告警通道")
    a = await db.get(AlertWebhook, alert_id)
    if a is None:
        raise HTTPException(status_code=404, detail="告警通道不存在")
    aname = a.name
    await db.delete(a)
    await db.commit()
    await alert_dispatcher.sync_enabled_count(db)
    await cluster_manager.broadcast_reload("alerts")
    await record_admin_audit(
        db, principal, action="alert.delete", resource_type="alert", resource_name=aname, request=request
    )
    return {"ok": True, "deleted_id": alert_id}


@router.post("/alerts/{alert_id}/test")
async def test_alert(
    alert_id: int,
    principal: AuthPrincipal = Depends(require_perm("alerts:write")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    if not principal.is_super_admin and principal.data_scope != "all":
        raise HTTPException(status_code=403, detail="权限不足：仅全局数据视野管理员可测试全平台告警通道")
    a = await db.get(AlertWebhook, alert_id)
    if a is None:
        raise HTTPException(status_code=404, detail="告警通道不存在")
    t0 = time.monotonic()
    ok, detail = await alert_dispatcher.send_single(
        a,
        event="test_ping",
        severity="info",
        title="OmniGate 告警连通性测试",
        detail=f"来自告警通道「{a.name}」的测试通知，收到即表示配置正常。",
    )
    latency_ms = int((time.monotonic() - t0) * 1000)
    return {"ok": ok, "detail": detail, "latency_ms": latency_ms}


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


@router.get("/prompts")
async def list_prompts(
    principal: AuthPrincipal = Depends(require_perm("prompts:read")),
    db: AsyncSession = Depends(get_db),
) -> list[dict[str, Any]]:
    rows = (await db.execute(select(PromptTemplate).order_by(desc(PromptTemplate.id)))).scalars().all()
    # B13: Isolate app-scoped Prompt templates so data_scope='own' users cannot read other tenants' app prompts
    if not principal.is_super_admin and principal.data_scope != "all":
        all_vks = (await db.execute(select(VirtualKey))).scalars().all()
        own_ids = {vk.id for vk in all_vks if principal.can_access_app(vk)}
        filtered = []
        for r in rows:
            sc = (r.target_scope or "").strip()
            if sc.startswith("app:"):
                aid = sc[4:].strip()
                if aid.isdigit() and int(aid) in own_ids:
                    filtered.append(r)
            else:
                filtered.append(r)
        rows = filtered
    return [_prompt_to_dict(r) for r in rows]


async def _validate_and_authorize_prompt_scope(
    db: AsyncSession,
    principal: AuthPrincipal,
    raw_scope: str,
    *,
    allow_missing_app_for_global_admin: bool = False,
) -> str:
    scope = (raw_scope or "").strip() or "global"
    if scope == "global":
        if not principal.is_super_admin and principal.data_scope != "all":
            raise HTTPException(status_code=403, detail="权限不足：仅全局管理员可管理全局 Prompt 模板")
        return "global"
    if scope.startswith("model:"):
        mname = scope[6:].strip()
        if not mname:
            raise HTTPException(status_code=400, detail="模型作用域不能为空（格式：model:<模型名>）")
        if not principal.is_super_admin and principal.data_scope != "all":
            raise HTTPException(status_code=403, detail="权限不足：仅全局管理员可管理模型级 Prompt 模板")
        return f"model:{mname}"
    if scope.startswith("app:"):
        raw_id = scope[4:].strip()
        if not raw_id.isdigit() or int(raw_id) <= 0:
            raise HTTPException(status_code=400, detail="应用作用域格式非法（格式：app:<应用ID>）")
        vk = await db.get(VirtualKey, int(raw_id))
        if vk is None:
            if allow_missing_app_for_global_admin and (principal.is_super_admin or principal.data_scope == "all"):
                return f"app:{int(raw_id)}"
            raise HTTPException(status_code=404, detail=f"作用域指向的应用不存在: {scope}")
        if not principal.can_access_app(vk):
            raise HTTPException(status_code=403, detail="权限不足：不可管理其他应用作用域的 Prompt 模板")
        return f"app:{vk.id}"
    raise HTTPException(status_code=400, detail="不支持的作用域格式（仅支持 global / model:<name> / app:<id>）")


@router.post("/prompts")
async def create_prompt(
    body: PromptTemplateCreateRequest,
    request: Request,
    principal: AuthPrincipal = Depends(require_perm("prompts:write")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    name = body.name.strip()
    content = body.content.strip()
    if not name or not content:
        raise HTTPException(status_code=400, detail="Prompt 模板名称和内容不能为空")
    if body.inject_mode not in {"prepend", "append", "replace"}:
        raise HTTPException(status_code=400, detail="不支持的注入模式")
    clean_scope = await _validate_and_authorize_prompt_scope(db, principal, body.target_scope)
    pt = PromptTemplate(
        name=name,
        description=body.description.strip(),
        version=1,
        content=content,
        target_scope=clean_scope,
        inject_mode=body.inject_mode,
        enabled=body.enabled,
    )
    db.add(pt)
    try:
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise HTTPException(status_code=409, detail=f"Prompt 模板名称已存在: {name}") from exc
    await db.refresh(pt)
    await create_config_snapshot(db, actor_username=principal.username, change_summary=f"新增 Prompt 模板: {pt.name}")
    await record_admin_audit(
        db,
        principal,
        action="prompt.create",
        resource_type="prompt",
        resource_name=pt.name,
        detail=f"scope={pt.target_scope}, mode={pt.inject_mode}",
        request=request,
    )
    return _prompt_to_dict(pt)


@router.patch("/prompts/{prompt_id}")
async def update_prompt(
    prompt_id: int,
    body: PromptTemplateUpdateRequest,
    request: Request,
    principal: AuthPrincipal = Depends(require_perm("prompts:write")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    pt = await db.get(PromptTemplate, prompt_id)
    if pt is None:
        raise HTTPException(status_code=404, detail="Prompt 模板不存在")
    # Authorize caller against existing template's scope first
    await _validate_and_authorize_prompt_scope(
        db, principal, pt.target_scope or "global", allow_missing_app_for_global_admin=True
    )
    data = body.model_dump(exclude_none=True)
    if "name" in data and not str(data["name"]).strip():
        raise HTTPException(status_code=400, detail="Prompt 模板名称不能为空")
    if "content" in data and not str(data["content"]).strip():
        raise HTTPException(status_code=400, detail="Prompt 模板内容不能为空")
    if "inject_mode" in data and data["inject_mode"] not in {"prepend", "append", "replace"}:
        raise HTTPException(status_code=400, detail="不支持的注入模式")
    if "target_scope" in data:
        data["target_scope"] = await _validate_and_authorize_prompt_scope(db, principal, str(data["target_scope"]))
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
    await create_config_snapshot(db, actor_username=principal.username, change_summary=f"更新 Prompt 模板: {pt.name}")
    await record_admin_audit(
        db,
        principal,
        action="prompt.update",
        resource_type="prompt",
        resource_name=pt.name,
        detail=f"version={pt.version}, enabled={pt.enabled}",
        request=request,
    )
    return _prompt_to_dict(pt)


@router.delete("/prompts/{prompt_id}")
async def delete_prompt(
    prompt_id: int,
    request: Request,
    principal: AuthPrincipal = Depends(require_perm("prompts:write")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    pt = await db.get(PromptTemplate, prompt_id)
    if pt is None:
        raise HTTPException(status_code=404, detail="Prompt 模板不存在")
    await _validate_and_authorize_prompt_scope(
        db, principal, pt.target_scope or "global", allow_missing_app_for_global_admin=True
    )
    pname = pt.name
    await db.delete(pt)
    await db.commit()
    await create_config_snapshot(db, actor_username=principal.username, change_summary=f"删除 Prompt 模板: {pname}")
    await record_admin_audit(
        db,
        principal,
        action="prompt.delete",
        resource_type="prompt",
        resource_name=pname,
        request=request,
    )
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
    max_rows = 5000
    stmt = (
        select(
            AuditLog.created_at,
            AuditLog.request_id,
            AuditLog.department,
            AuditLog.key_value,
            AuditLog.caller_user,
            AuditLog.caller_trace_id,
            AuditLog.logical_model,
            AuditLog.provider_name,
            AuditLog.provider_key_label,
            AuditLog.status_code,
            AuditLog.ttft_ms,
            AuditLog.total_ms,
            AuditLog.prompt_tokens,
            AuditLog.completion_tokens,
            AuditLog.cached_tokens,
            AuditLog.cache_write_tokens,
            AuditLog.free_tokens_consumed,
            AuditLog.cost_cny,
            AuditLog.tags,
            AuditLog.cost_tags,
        )
        .order_by(desc(AuditLog.id))
        .limit(max_rows + 1)
    )
    if allowed_keys is not None:
        if not allowed_keys:
            rows = []
        else:
            stmt = stmt.where(AuditLog.key_value.in_(allowed_keys))
            if since is not None:
                stmt = stmt.where(AuditLog.created_at >= since)
            rows = list((await db.execute(stmt)).all())
    else:
        if since is not None:
            stmt = stmt.where(AuditLog.created_at >= since)
        rows = list((await db.execute(stmt)).all())

    truncated = len(rows) > max_rows
    if truncated:
        rows = rows[:max_rows]

    tz_offset_h = int(settings.omnigate_timezone_offset_hours)
    tz_label = f"UTC{tz_offset_h:+d}"
    tz_delta = timedelta(hours=tz_offset_h)
    buf = io.StringIO()
    writer = csv.writer(buf)

    writer.writerow(
        [
            f"时间({tz_label})",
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
            "缓存命中 Tokens",
            "缓存写入 Tokens",
            "免费额度抵扣 Tokens",
            "费用(CNY)",
            "标签",
            "成本标签",
        ]
    )
    for r in rows:
        local_dt = _to_local_csv_dt(r.created_at, tz_delta)
        writer.writerow(
            [
                local_dt.strftime("%Y-%m-%d %H:%M:%S") if local_dt else "",
                _safe_csv_cell(r.request_id),
                _safe_csv_cell(r.department or "默认部门"),
                _safe_csv_cell(_mask_app_key(r.key_value)),
                _safe_csv_cell(r.caller_user or ""),
                _safe_csv_cell(r.caller_trace_id or ""),
                _safe_csv_cell(r.logical_model),
                _safe_csv_cell(r.provider_name),
                _safe_csv_cell(r.provider_key_label),
                r.status_code,
                r.ttft_ms,
                r.total_ms,
                r.prompt_tokens,
                r.completion_tokens,
                int(r.cached_tokens or 0),
                int(r.cache_write_tokens or 0),
                int(r.free_tokens_consumed or 0),
                f"{float(r.cost_cny or 0.0):.6f}",
                _safe_csv_cell(r.tags),
                _safe_csv_cell(r.cost_tags or ""),
            ]
        )

    csv_bytes = ("\ufeff" + buf.getvalue()).encode("utf-8")
    filename = f"omnigate_billing_{datetime.now().strftime('%Y%m%d_%H%M%S')}.csv"
    return Response(
        content=csv_bytes,
        media_type="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "X-OmniGate-Truncated": "true" if truncated else "false",
        },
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
    if low.startswith(("javascript:", "data:", "vbscript:")) or cleaned.startswith("//"):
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
    if not principal.is_super_admin and principal.data_scope != "all":
        raise HTTPException(status_code=403, detail="权限不足：仅全局数据视野管理员可修改平台动态菜单树")
    code = body.code.strip()
    if not _SAFE_MENU_CODE_RE.match(code):
        raise HTTPException(status_code=400, detail="资源标识仅支持字母开头，含字母/数字/下划线/短横线（2~61位）")
    if body.node_type not in {"directory", "menu", "button"}:
        raise HTTPException(status_code=400, detail="节点类型仅支持 directory / menu / button")
    if body.route_type not in {"builtin", "iframe", "external"}:
        raise HTTPException(status_code=400, detail="打开方式仅支持 builtin / iframe / external")

    if body.node_type == "button" and body.parent_id is None:
        raise HTTPException(status_code=400, detail="按钮权限必须挂在「菜单」节点下，不可为顶级节点")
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
    if not principal.is_super_admin and principal.data_scope != "all":
        raise HTTPException(status_code=403, detail="权限不足：仅全局数据视野管理员可修改平台动态菜单树")
    item = await db.get(MenuItem, menu_id)
    if item is None:
        raise HTTPException(status_code=404, detail="菜单资源不存在")

    if body.clear_parent:
        if item.node_type == "button":
            raise HTTPException(status_code=400, detail="按钮必须归属于某个菜单节点")
        item.parent_id = None
    elif body.parent_id is not None and body.parent_id != item.parent_id:
        if item.node_type == "directory":
            raise HTTPException(status_code=400, detail="目录节点不支持设置上级节点")
        if body.parent_id == item.id:
            raise HTTPException(status_code=400, detail="不能将自身设为上级节点")
        parent = await db.get(MenuItem, body.parent_id)
        if parent is None:
            raise HTTPException(status_code=400, detail="上级节点不存在")
        if item.node_type == "button" and parent.node_type != "menu":
            raise HTTPException(status_code=400, detail="按钮权限必须挂在「菜单」节点下")
        if item.node_type == "menu" and parent.node_type != "directory":
            raise HTTPException(status_code=400, detail="菜单的上级只能是「目录」节点")
        # Walk ancestors to prevent tree cycles
        cursor = parent
        seen_ancestors = {item.id}
        while cursor is not None:
            if cursor.id in seen_ancestors:
                raise HTTPException(status_code=400, detail="检测到菜单层级循环引用，无法变更上级节点")
            seen_ancestors.add(cursor.id)
            cursor = await db.get(MenuItem, cursor.parent_id) if cursor.parent_id is not None else None
        item.parent_id = body.parent_id

    if body.name is not None and body.name.strip():
        item.name = body.name.strip()
    if not item.is_system:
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
    if not principal.is_super_admin and principal.data_scope != "all":
        raise HTTPException(status_code=403, detail="权限不足：仅全局数据视野管理员可修改平台动态菜单树")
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
    if code in RESERVED_SUPER_ROLE_CODES:
        raise HTTPException(status_code=400, detail=f"安全策略：{code} 为系统保留超级管理员标识，禁止创建")
    if body.data_scope not in {"all", "own"}:
        raise HTTPException(status_code=400, detail="数据范围仅支持 all 或 own")
    has_wildcard = any(str(p).strip() == "*" for p in (body.permissions or []))
    if has_wildcard and not principal.is_super_admin:
        raise HTTPException(status_code=403, detail="仅超级管理员可创建包含全平台通配符 (*) 的角色")
    if not principal.is_super_admin:
        if body.data_scope == "all" and principal.data_scope != "all":
            raise HTTPException(status_code=403, detail="安全策略：不可创建数据范围高于自身的角色")
        for pcode in body.permissions or []:
            ps = str(pcode).strip()
            if ps and not principal.has_perm(ps):
                raise HTTPException(status_code=403, detail=f"安全策略：不可授予自身不具备的权限 ({ps})")
    _, extra_codes = await get_all_menus_and_perm_codes(db)
    cleaned_perms = ["*"] if has_wildcard else expand_permissions(body.permissions, extra_codes)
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
    existing_raw_perms = _safe_json_loads(r.permissions_json, [])
    _assert_principal_dominates_role(principal, r.code, existing_raw_perms, r.data_scope, "修改")
    _, extra_codes = await get_all_menus_and_perm_codes(db)
    if body.name is not None and body.name.strip():
        r.name = body.name.strip()
    if body.description is not None:
        r.description = body.description.strip()
    if r.code not in RESERVED_SUPER_ROLE_CODES:
        if body.data_scope is not None:
            if body.data_scope not in {"all", "own"}:
                raise HTTPException(status_code=400, detail="数据范围仅支持 all 或 own")
            if not principal.is_super_admin and body.data_scope == "all" and principal.data_scope != "all":
                raise HTTPException(status_code=403, detail="安全策略：不可将角色数据范围提升至高于自身")
            r.data_scope = body.data_scope
        if body.permissions is not None:
            has_wildcard = any(str(p).strip() == "*" for p in body.permissions)
            if has_wildcard and not principal.is_super_admin:
                raise HTTPException(status_code=403, detail="仅超级管理员可授予全平台通配符 (*) 权限")
            if not principal.is_super_admin:
                for pcode in body.permissions:
                    ps = str(pcode).strip()
                    if ps and not principal.has_perm(ps):
                        raise HTTPException(status_code=403, detail=f"安全策略：不可授予自身不具备的权限 ({ps})")
            cleaned_perms = ["*"] if has_wildcard else expand_permissions(body.permissions, extra_codes)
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
    _assert_principal_dominates_role(
        principal, r.code, _safe_json_loads(r.permissions_json, []), r.data_scope, "删除"
    )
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
    email: str = ""
    password: str
    role: str = "developer"
    allowed_app_ids: list[int] = []


class AdminUserUpdateRequest(BaseModel):
    display_name: str | None = None
    email: str | None = None
    password: str | None = None
    role: str | None = None
    allowed_app_ids: list[int] | None = None
    active: bool | None = None


def _validate_optional_email(raw: str) -> str:
    val = raw.strip()
    if not val:
        return ""
    if any(ch in val for ch in ("\r", "\n", " ")) or "@" not in val or len(val) > 120:
        raise HTTPException(status_code=400, detail="邮箱格式不合法")
    local, _, domain = val.partition("@")
    if not local or not domain or "." not in domain:
        raise HTTPException(status_code=400, detail="邮箱格式不合法")
    return val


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
        "email": getattr(u, "email", "") or "",
        "role": u.role,
        "role_name": r_obj.name if r_obj else u.role,
        "data_scope": (r_obj.data_scope if r_obj else "all") or "all",
        "allowed_app_ids": [int(x) for x in app_ids if str(x).isdigit()],
        "active": u.active,
        "last_login_at": u.last_login_at.isoformat() if u.last_login_at else None,
        "created_at": u.created_at.isoformat() if u.created_at else None,
    }


@router.get("/users")
async def list_admin_users(
    principal: AuthPrincipal = Depends(require_perm("rbac:manage")),
    db: AsyncSession = Depends(get_db),
) -> list[dict[str, Any]]:
    if not principal.is_super_admin and principal.data_scope != "all":
        raise HTTPException(status_code=403, detail="权限不足：仅全局数据视野管理员可查看平台成员列表")
    rows = (await db.execute(select(AdminUser).order_by(AdminUser.id))).scalars().all()
    roles = {r.code: r for r in (await db.execute(select(Role))).scalars().all()}
    return [_admin_user_to_dict(u, roles) for u in rows]


def _assert_principal_dominates_role(
    principal: AuthPrincipal,
    role_code: str,
    role_perms_raw: list[Any],
    role_data_scope: str,
    action_label: str,
) -> None:
    """Prevent non-super-admin RBAC managers from escalating privilege via user assignment or config import."""
    if principal.is_super_admin:
        return
    clean_perms = [str(p).strip() for p in (role_perms_raw or []) if str(p).strip()]
    if role_code in RESERVED_SUPER_ROLE_CODES or "*" in clean_perms:
        raise HTTPException(status_code=403, detail=f"仅超级管理员可{action_label}超级管理员或全通配符 (*) 角色")
    if role_data_scope == "all" and principal.data_scope != "all":
        raise HTTPException(status_code=403, detail=f"安全策略：不可{action_label}数据范围高于自身的角色")
    for pcode in clean_perms:
        if not principal.has_perm(pcode):
            raise HTTPException(status_code=403, detail=f"安全策略：不可{action_label}包含自身不具备权限 ({pcode}) 的角色")


@router.post("/users")
async def create_admin_user(
    body: AdminUserCreateRequest,
    request: Request,
    principal: AuthPrincipal = Depends(require_perm("rbac:manage")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    if not principal.is_super_admin and principal.data_scope != "all":
        raise HTTPException(status_code=403, detail="权限不足：仅全局数据视野管理员可创建平台成员")
    uname = body.username.strip()
    if len(uname) < 2:
        raise HTTPException(status_code=400, detail="用户名长度不能少于 2 位")
    if uname.lower() == settings.omnigate_admin_user.strip().lower():
        raise HTTPException(status_code=403, detail="安全策略：不可创建与系统内置超级管理员同名的账号")
    if len(body.password.strip()) < 6:
        raise HTTPException(status_code=400, detail="密码去除首尾空白后长度不能少于 6 位")
    clean_email = _validate_optional_email(body.email)
    role_row = (await db.execute(select(Role).where(Role.code == body.role.strip()))).scalar_one_or_none()
    if role_row is None:
        raise HTTPException(status_code=400, detail=f"角色不存在: {body.role}")
    role_perms_raw = _safe_json_loads(role_row.permissions_json, [])
    _assert_principal_dominates_role(principal, role_row.code, role_perms_raw, role_row.data_scope, "授予")
    # B13: Scoped RBAC manager cannot assign apps outside their own accessible scope
    clean_app_ids = sorted(set(body.allowed_app_ids))
    if clean_app_ids and not principal.is_super_admin and principal.data_scope != "all":
        all_vks = (await db.execute(select(VirtualKey))).scalars().all()
        own_ids = {vk.id for vk in all_vks if principal.can_access_app(vk)}
        if not set(clean_app_ids).issubset(own_ids):
            raise HTTPException(status_code=403, detail="安全策略：不可为成员分配超出自身数据范围的应用权限")
    u = AdminUser(
        username=uname,
        display_name=body.display_name.strip() or uname,
        email=clean_email,
        password_hash=hash_password(body.password),
        role=role_row.code,
        allowed_app_ids_json=json.dumps(clean_app_ids),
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
    if not principal.is_super_admin and principal.data_scope != "all":
        raise HTTPException(status_code=403, detail="权限不足：仅全局数据视野管理员可修改平台成员")
    u = await db.get(AdminUser, user_id)
    if u is None:
        raise HTTPException(status_code=404, detail="成员不存在")
    cur_role_row = (await db.execute(select(Role).where(Role.code == u.role))).scalar_one_or_none()
    is_self = principal.user_id is not None and u.id == principal.user_id
    if cur_role_row is not None and not is_self:
        _assert_principal_dominates_role(
            principal,
            cur_role_row.code,
            _safe_json_loads(cur_role_row.permissions_json, []),
            cur_role_row.data_scope,
            "修改",
        )
    elif u.role in RESERVED_SUPER_ROLE_CODES and not principal.is_super_admin:
        raise HTTPException(status_code=403, detail="仅超级管理员可修改超级管理员或全通配符角色账号")
    changes: list[str] = []
    if body.display_name is not None:
        u.display_name = body.display_name.strip() or u.username
    if body.email is not None:
        u.email = _validate_optional_email(body.email)
        changes.append("email")
    if body.role is not None:
        role_row = (await db.execute(select(Role).where(Role.code == body.role.strip()))).scalar_one_or_none()
        if role_row is None:
            raise HTTPException(status_code=400, detail=f"角色不存在: {body.role}")
        if is_self and role_row.code != u.role:
            raise HTTPException(status_code=400, detail="不能修改当前登录账号自身的角色，以防权限锁定")
        _assert_principal_dominates_role(
            principal,
            role_row.code,
            _safe_json_loads(role_row.permissions_json, []),
            role_row.data_scope,
            "授予",
        )
        old_role = u.role
        u.role = role_row.code
        if old_role != role_row.code:
            u.token_version = int(getattr(u, "token_version", 1) or 1) + 1
        changes.append(f"role={role_row.code}")
    if body.allowed_app_ids is not None:
        clean_app_ids = sorted(set(body.allowed_app_ids))
        if not principal.is_super_admin and principal.data_scope != "all":
            if is_self:
                raise HTTPException(status_code=403, detail="安全策略：不可自行扩展自身负责的应用范围")
            all_vks = (await db.execute(select(VirtualKey))).scalars().all()
            own_ids = {vk.id for vk in all_vks if principal.can_access_app(vk)}
            if not set(clean_app_ids).issubset(own_ids):
                raise HTTPException(status_code=403, detail="安全策略：不可为成员分配超出自身数据范围的应用权限")
        u.allowed_app_ids_json = json.dumps(clean_app_ids)
        changes.append(f"apps={len(clean_app_ids)}")
    if body.active is not None:
        if is_self and not body.active:
            raise HTTPException(status_code=400, detail="不能停用当前登录的自身账号")
        was_active = bool(u.active)
        u.active = body.active
        if was_active and not body.active:
            u.token_version = int(getattr(u, "token_version", 1) or 1) + 1
        changes.append(f"active={body.active}")
    if body.password:
        if len(body.password.strip()) < 6:
            raise HTTPException(status_code=400, detail="密码去除首尾空白后长度不能少于 6 位")
        u.password_hash = hash_password(body.password)
        u.token_version = int(getattr(u, "token_version", 1) or 1) + 1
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
    if not principal.is_super_admin and principal.data_scope != "all":
        raise HTTPException(status_code=403, detail="权限不足：仅全局数据视野管理员可删除平台成员")
    u = await db.get(AdminUser, user_id)
    if u is None:
        raise HTTPException(status_code=404, detail="成员不存在")
    if principal.user_id is not None and u.id == principal.user_id:
        raise HTTPException(status_code=400, detail="不能删除当前登录的自身账号")
    cur_role_row = (await db.execute(select(Role).where(Role.code == u.role))).scalar_one_or_none()
    if cur_role_row is not None:
        _assert_principal_dominates_role(
            principal,
            cur_role_row.code,
            _safe_json_loads(cur_role_row.permissions_json, []),
            cur_role_row.data_scope,
            "删除",
        )
    elif u.role in RESERVED_SUPER_ROLE_CODES and not principal.is_super_admin:
        raise HTTPException(status_code=403, detail="仅超级管理员可删除超级管理员或全通配符角色账号")
    uname = u.username
    await db.execute(update(VirtualKey).where(VirtualKey.owner_user_id == user_id).values(owner_user_id=None))
    await db.delete(u)
    await db.commit()
    await record_admin_audit(
        db, principal, action="user.delete", resource_type="user", resource_name=uname, request=request
    )
    return {"ok": True, "deleted_id": user_id}


def _build_admin_audit_filters(
    resource_type: str = "all",
    q: str = "",
    hours: int = 0,
) -> list[Any]:
    filters: list[Any] = []
    res_clean = (resource_type or "").strip()
    if res_clean and res_clean != "all":
        filters.append(AdminAuditLog.resource_type == res_clean)
    q_clean = (q or "").strip()
    if q_clean:
        escaped_q = q_clean.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        like_pat = f"%{escaped_q}%"
        filters.append(
            or_(
                AdminAuditLog.actor_username.ilike(like_pat, escape="\\"),
                AdminAuditLog.action.ilike(like_pat, escape="\\"),
                AdminAuditLog.resource_name.ilike(like_pat, escape="\\"),
                AdminAuditLog.detail.ilike(like_pat, escape="\\"),
                AdminAuditLog.client_ip.ilike(like_pat, escape="\\"),
            )
        )
    if hours and hours > 0:
        cutoff = datetime.now(timezone.utc) - timedelta(hours=hours)
        filters.append(AdminAuditLog.created_at >= cutoff)
    return filters


@router.get("/admin-audit-logs", dependencies=[Depends(require_perm("admin_audit:read"))])
async def list_admin_audit_logs(
    resource_type: str = Query(default="all"),
    q: str = Query(default=""),
    hours: int = Query(default=0, ge=0, le=8760),
    limit: int = Query(default=100, ge=1, le=300),
    offset: int = Query(default=0, ge=0),
    paginated: bool = Query(default=False),
    db: AsyncSession = Depends(get_db),
) -> Any:
    filters = _build_admin_audit_filters(resource_type=resource_type, q=q, hours=hours)
    stmt = select(AdminAuditLog).where(*filters).order_by(desc(AdminAuditLog.id)).offset(offset).limit(limit)
    rows = (await db.execute(stmt)).scalars().all()
    items = [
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
    if not paginated:
        return items
    total = (await db.scalar(select(func.count(AdminAuditLog.id)).where(*filters))) or 0
    return {"items": items, "total": int(total), "limit": limit, "offset": offset}


@router.get("/admin-audit-logs/export", dependencies=[Depends(require_perm("admin_audit:read"))])
async def export_admin_audit_csv(
    resource_type: str = Query(default="all"),
    q: str = Query(default=""),
    hours: int = Query(default=0, ge=0, le=8760),
    db: AsyncSession = Depends(get_db),
) -> Response:
    max_rows = 2000
    filters = _build_admin_audit_filters(resource_type=resource_type, q=q, hours=hours)
    stmt = select(AdminAuditLog).where(*filters).order_by(desc(AdminAuditLog.id)).limit(max_rows + 1)
    rows = list((await db.execute(stmt)).scalars().all())
    truncated = len(rows) > max_rows
    if truncated:
        rows = rows[:max_rows]

    tz_offset_h = int(settings.omnigate_timezone_offset_hours)
    tz_label = f"UTC{tz_offset_h:+d}"
    tz_delta = timedelta(hours=tz_offset_h)

    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow([f"时间({tz_label})", "操作人", "角色", "动作", "资源类型", "操作对象", "变更明细", "来源 IP"])
    for r in rows:
        local_dt = _to_local_csv_dt(r.created_at, tz_delta)
        writer.writerow(
            [
                local_dt.strftime("%Y-%m-%d %H:%M:%S") if local_dt else "",
                _safe_csv_cell(r.actor_username),
                _safe_csv_cell(r.actor_role),
                _safe_csv_cell(r.action),
                _safe_csv_cell(r.resource_type),
                _safe_csv_cell(r.resource_name),
                _safe_csv_cell(r.detail),
                _safe_csv_cell(r.client_ip),
            ]
        )
    csv_bytes = ("\ufeff" + buf.getvalue()).encode("utf-8")
    filename = f"omnigate_admin_audit_{datetime.now().strftime('%Y%m%d_%H%M%S')}.csv"
    return Response(
        content=csv_bytes,
        media_type="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "X-OmniGate-Truncated": "true" if truncated else "false",
        },
    )


# ==================== CONFIG BACKUP EXPORT / IMPORT (SANITIZED) ====================


class ConfigImportRequest(BaseModel):
    bundle: dict[str, Any]
    dry_run: bool = False


def _safe_json_loads(raw: str | None, fallback: Any) -> Any:
    try:
        val = json.loads(raw or "")
        return val if isinstance(val, type(fallback)) else fallback
    except Exception:
        return fallback


_EXPORTABLE_CONFIG_MODULES: frozenset[str] = frozenset(
    {"plugins", "routing_rules", "prompts", "roles", "menus"}
)


@router.get("/config/export")
async def export_config_bundle(
    modules: str | None = Query(default=None),
    principal: AuthPrincipal = Depends(require_perm("rbac:manage")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """导出脱敏后的平台配置快照（插件、Prompt 模板、路由规则、角色、动态菜单），不包含任何上游密钥。"""
    if not principal.is_super_admin and principal.data_scope != "all":
        raise HTTPException(status_code=403, detail="安全策略：仅全局数据视野管理员可导出平台配置快照")

    selected: set[str] | None = None
    if modules is not None and modules != "":
        raw_tokens = [part.strip().lower() for part in modules.split(",") if part.strip()]
        if not raw_tokens:
            raise HTTPException(
                status_code=400,
                detail=f"modules 参数无效，有效模块为：{', '.join(sorted(_EXPORTABLE_CONFIG_MODULES))}",
            )
        unknown = sorted(set(raw_tokens) - _EXPORTABLE_CONFIG_MODULES)
        if unknown:
            raise HTTPException(
                status_code=400,
                detail=f"不支持的导出模块：{', '.join(unknown)}（有效模块：{', '.join(sorted(_EXPORTABLE_CONFIG_MODULES))}）",
            )
        selected = set(raw_tokens)

    bundle: dict[str, Any] = {
        "schema_version": "omnigate.config.v1",
        "exported_at": datetime.now(timezone.utc).isoformat(),
        "note": "已自动脱敏：不包含上游供应商 API Key、应用 App Key 与用户密码哈希",
    }
    if selected is not None:
        bundle["selected_modules"] = sorted(selected)

    def _want(mod: str) -> bool:
        return selected is None or mod in selected

    if _want("plugins"):
        plugins_rows = (
            (await db.execute(select(PluginConfig).order_by(PluginConfig.priority))).scalars().all()
            if principal.has_perm("plugins:read")
            else []
        )
        bundle["plugins"] = [
            {
                "plugin_name": p.name,
                "enabled": p.enabled,
                "priority": p.priority,
                "fail_mode": p.fail_mode,
                "config": _safe_json_loads(p.config_json, {}),
            }
            for p in plugins_rows
        ]

    if _want("prompts"):
        prompts_rows = (
            (await db.execute(select(PromptTemplate).order_by(PromptTemplate.id))).scalars().all()
            if principal.has_perm("prompts:read")
            else []
        )
        bundle["prompts"] = [
            {
                "name": pt.name,
                "description": pt.description,
                "content": pt.content,
                "target_scope": pt.target_scope,
                "inject_mode": pt.inject_mode,
                "enabled": pt.enabled,
            }
            for pt in prompts_rows
        ]

    if _want("routing_rules"):
        rules_rows = (
            (await db.execute(select(RoutingRule).order_by(RoutingRule.priority, RoutingRule.id))).scalars().all()
            if principal.has_perm("models:read")
            else []
        )
        bundle["routing_rules"] = [
            {
                "name": rr.name,
                "description": rr.description,
                "priority": rr.priority,
                "enabled": rr.enabled,
                "match_model": rr.match_model,
                "match_department": rr.match_department,
                "match_app_id": rr.match_app_id,
                "min_chars": rr.min_chars,
                "require_tools": rr.require_tools,
                "require_media": rr.require_media,
                "target_models": _safe_json_loads(rr.target_models_json, []),
            }
            for rr in rules_rows
        ]

    if _want("roles"):
        roles_rows = (await db.execute(select(Role).order_by(Role.id))).scalars().all()
        bundle["roles"] = [
            {
                "code": r.code,
                "name": r.name,
                "description": r.description,
                "data_scope": r.data_scope,
                "permissions": _safe_json_loads(r.permissions_json, []),
            }
            for r in roles_rows
            if r.code not in RESERVED_SUPER_ROLE_CODES
        ]

    if _want("menus"):
        menus_rows = (await db.execute(select(MenuItem).order_by(MenuItem.sort_order, MenuItem.id))).scalars().all()
        menu_code_by_id = {m.id: m.code for m in menus_rows}
        bundle["menus"] = [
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
        ]

    return bundle


@router.post("/config/import")
async def import_config_bundle(
    body: ConfigImportRequest,
    request: Request,
    principal: AuthPrincipal = Depends(require_perm("rbac:manage")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    bundle = body.bundle or {}
    if not isinstance(bundle, dict) or bundle.get("schema_version") != "omnigate.config.v1":
        raise HTTPException(status_code=400, detail="不支持的配置快照版本（需要 omnigate.config.v1）")

    summary = {
        "plugins_updated": 0,
        "prompts_upserted": 0,
        "routing_rules_upserted": 0,
        "roles_upserted": 0,
        "menus_upserted": 0,
    }

    def _safe_int(val: Any, default: int, field_label: str) -> int:
        if val is None or val == "":
            return default
        try:
            if isinstance(val, bool):
                raise ValueError("bool")
            return int(val)
        except (TypeError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=f"配置字段 {field_label} 必须是有效整数") from exc

    # Pre-validate permissions & inputs BEFORE creating/pruning any backup ConfigSnapshot so rejected
    # requests (400/403) can never spam or erase real historical snapshots.
    plugins_list = bundle.get("plugins") if isinstance(bundle.get("plugins"), list) else []
    prompts_list = bundle.get("prompts") if isinstance(bundle.get("prompts"), list) else []
    rules_list = bundle.get("routing_rules") if isinstance(bundle.get("routing_rules"), list) else []
    raw_menus_list = bundle.get("menus") if isinstance(bundle.get("menus"), list) else []
    roles_list = bundle.get("roles") if isinstance(bundle.get("roles"), list) else []

    if plugins_list and not principal.is_super_admin:
        if not principal.has_perm("plugins:write") or principal.data_scope != "all":
            raise HTTPException(status_code=403, detail="安全策略：导入插件配置需要全局 plugins:write 权限")
    if prompts_list and not principal.is_super_admin:
        if not principal.has_perm("prompts:write") or principal.data_scope != "all":
            raise HTTPException(status_code=403, detail="安全策略：导入 Prompt 模板需要全局 prompts:write 权限")
    if rules_list and not principal.is_super_admin:
        if not principal.has_perm("models:write") or principal.data_scope != "all":
            raise HTTPException(status_code=403, detail="安全策略：导入路由规则需要全局 models:write 权限")
    if raw_menus_list and not principal.is_super_admin and principal.data_scope != "all":
        raise HTTPException(status_code=403, detail="安全策略：导入动态菜单与按钮需要全局数据视野权限")

    for p_in in plugins_list:
        if not isinstance(p_in, dict):
            continue
        pname = str(p_in.get("plugin_name") or p_in.get("name") or "").strip()
        if not pname:
            continue
        raw_enabled = p_in.get("enabled")
        if "enabled" in p_in and raw_enabled is not None and not isinstance(raw_enabled, bool):
            raise HTTPException(status_code=400, detail=f"插件 {pname} 的 enabled 字段必须是布尔值")
        if p_in.get("priority") is not None:
            prio_chk = _safe_int(p_in.get("priority"), 0, f"plugins.{pname}.priority")
            if prio_chk < 1 or prio_chk > 999:
                raise HTTPException(status_code=400, detail=f"插件 {pname} 的 priority 必须在 1~999 之间")
        _validate_plugin_update_payload(
            pname,
            principal,
            enabled=raw_enabled if isinstance(raw_enabled, bool) else None,
            fail_mode=str(p_in["fail_mode"]) if p_in.get("fail_mode") is not None else None,
            config=p_in.get("config") if isinstance(p_in.get("config"), dict) else None,
        )

    for rr_in in rules_list:
        if not isinstance(rr_in, dict):
            continue
        rname = str(rr_in.get("name") or "").strip()
        raw_targets = rr_in.get("target_models")
        targets = [str(m).strip() for m in raw_targets if str(m).strip()] if isinstance(raw_targets, list) else []
        if not rname or not targets:
            continue
        _safe_int(rr_in.get("priority"), 10, f"routing_rules.{rname}.priority")
        _safe_int(rr_in.get("min_chars"), 0, f"routing_rules.{rname}.min_chars")
        if rr_in.get("match_app_id") is not None:
            _safe_int(rr_in.get("match_app_id"), 0, f"routing_rules.{rname}.match_app_id")

    for pt_in in prompts_list:
        if not isinstance(pt_in, dict):
            continue
        pname = str(pt_in.get("name") or "").strip()
        pcontent = str(pt_in.get("content") or "").strip()
        if not pname or not pcontent:
            continue
        raw_scope = str(pt_in.get("target_scope") or "global").strip()
        if raw_scope != "global":
            if raw_scope.startswith("model:") and len(raw_scope) > 6:
                pass
            elif raw_scope.startswith("app:") and raw_scope[4:].isdigit():
                pass
            else:
                raise HTTPException(status_code=400, detail=f"Prompt 模板「{pname}」的 target_scope 不合法：{raw_scope}")

    existing_menus_check = {m.code: m for m in (await db.execute(select(MenuItem))).scalars().all()}
    for m_in in raw_menus_list:
        if not isinstance(m_in, dict):
            continue
        code = str(m_in.get("code") or "").strip()
        if not code or not _SAFE_MENU_CODE_RE.match(code):
            continue
        node_type = str(m_in.get("node_type") or "menu").strip()
        if node_type not in {"directory", "menu", "button"}:
            raise HTTPException(status_code=400, detail=f"菜单 {code} 的 node_type 不合法：{node_type}")
        route_type = str(m_in.get("route_type") or "builtin")
        if route_type not in {"builtin", "iframe", "external"}:
            route_type = "builtin"
        _safe_int(m_in.get("sort_order"), 100, f"menus.{code}.sort_order")
        cur_m_chk = existing_menus_check.get(code)
        eff_node_type = cur_m_chk.node_type if cur_m_chk is not None else node_type
        _validate_menu_url(str(m_in.get("external_url") or ""), route_type if eff_node_type == "menu" else "builtin")

    existing_roles_check = {r.code: r for r in (await db.execute(select(Role))).scalars().all()}
    for r_in in roles_list:
        if not isinstance(r_in, dict):
            continue
        rcode = str(r_in.get("code") or "").strip().lower()
        if not rcode or rcode in RESERVED_SUPER_ROLE_CODES or not _SAFE_ROLE_CODE_RE.match(rcode):
            continue
        raw_perms = r_in.get("permissions") if isinstance(r_in.get("permissions"), list) else []
        dscope = r_in.get("data_scope") if r_in.get("data_scope") in {"all", "own"} else "all"
        _assert_principal_dominates_role(principal, rcode, raw_perms, dscope, "导入")
        cur_r = existing_roles_check.get(rcode)
        if cur_r is not None:
            _assert_principal_dominates_role(
                principal, cur_r.code, _safe_json_loads(cur_r.permissions_json, []), cur_r.data_scope, "覆盖"
            )

    if not body.dry_run:
        await create_config_snapshot(
            db,
            actor_username=principal.username,
            change_summary="导入 JSON 配置快照前自动备份",
        )

    # 1. Plugins
    for p_in in plugins_list:
        if not isinstance(p_in, dict):
            continue
        pname = str(p_in.get("plugin_name") or p_in.get("name") or "").strip()
        if not pname:
            continue
        row = await db.get(PluginConfig, pname)
        if row is not None:
            raw_enabled = p_in.get("enabled")
            if "enabled" in p_in and raw_enabled is not None and not isinstance(raw_enabled, bool):
                raise HTTPException(status_code=400, detail=f"插件 {pname} 的 enabled 字段必须是布尔值")
            prio_val = _safe_int(p_in.get("priority"), row.priority, f"plugins.{pname}.priority") if p_in.get("priority") is not None else None
            if prio_val is not None and (prio_val < 1 or prio_val > 999):
                raise HTTPException(status_code=400, detail=f"插件 {pname} 的 priority 必须在 1~999 之间")
            sanitized_cfg = _validate_plugin_update_payload(
                pname,
                principal,
                enabled=raw_enabled if isinstance(raw_enabled, bool) else None,
                fail_mode=str(p_in["fail_mode"]) if p_in.get("fail_mode") is not None else None,
                config=p_in.get("config") if isinstance(p_in.get("config"), dict) else None,
            )
            summary["plugins_updated"] += 1
            if not body.dry_run:
                if isinstance(raw_enabled, bool):
                    row.enabled = raw_enabled
                if prio_val is not None:
                    row.priority = prio_val
                if p_in.get("fail_mode") in {"closed", "open"}:
                    row.fail_mode = p_in["fail_mode"]
                if sanitized_cfg is not None:
                    row.config_json = json.dumps(sanitized_cfg, ensure_ascii=False)

    # 2. Prompts
    existing_prompts = {pt.name: pt for pt in (await db.execute(select(PromptTemplate))).scalars().all()}
    prompts_list = bundle.get("prompts") if isinstance(bundle.get("prompts"), list) else []
    if prompts_list and not principal.is_super_admin:
        if not principal.has_perm("prompts:write") or principal.data_scope != "all":
            raise HTTPException(status_code=403, detail="安全策略：导入 Prompt 模板需要全局 prompts:write 权限")
    for pt_in in prompts_list:
        if not isinstance(pt_in, dict):
            continue
        name = str(pt_in.get("name") or "").strip()
        content = str(pt_in.get("content") or "").strip()
        if not name or not content:
            continue
        inject_mode = str(pt_in.get("inject_mode") or "prepend")
        if inject_mode not in {"prepend", "append", "replace"}:
            inject_mode = "prepend"
        raw_scope = str(pt_in.get("target_scope") or "global").strip()
        if raw_scope != "global":
            if raw_scope.startswith("model:") and len(raw_scope) > 6:
                pass
            elif raw_scope.startswith("app:") and raw_scope[4:].isdigit():
                pass
            else:
                raise HTTPException(status_code=400, detail=f"Prompt 模板「{name}」的 target_scope 不合法：{raw_scope}")
        summary["prompts_upserted"] += 1
        if not body.dry_run:
            cur = existing_prompts.get(name)
            if cur is None:
                new_pt = PromptTemplate(
                    name=name,
                    description=str(pt_in.get("description") or ""),
                    content=content,
                    target_scope=raw_scope,
                    inject_mode=inject_mode,
                    enabled=bool(pt_in.get("enabled", True)),
                    version=1,
                )
                db.add(new_pt)
                existing_prompts[name] = new_pt
            else:
                if cur.content != content:
                    cur.version = int(cur.version or 1) + 1
                cur.content = content
                if "description" in pt_in:
                    cur.description = str(pt_in.get("description") or "")
                cur.target_scope = raw_scope
                cur.inject_mode = inject_mode
                cur.enabled = bool(pt_in.get("enabled", cur.enabled))

    # 2b. Routing Rules (optional; keyed by composite identity so same-name rules with different matchers don't collide)
    rules_list = bundle.get("routing_rules") if isinstance(bundle.get("routing_rules"), list) else []
    if rules_list and not principal.is_super_admin:
        if not principal.has_perm("models:write") or principal.data_scope != "all":
            raise HTTPException(status_code=403, detail="安全策略：导入路由规则需要全局 models:write 权限")
    if rules_list:
        def _rule_key(name: str, match_model: str, match_dept: str, match_app_id: int | None) -> tuple[str, str, str, int | None]:
            return (name, match_model or "*", match_dept or "", match_app_id)

        all_existing_rules = list((await db.execute(select(RoutingRule))).scalars().all())
        existing_rules = {
            _rule_key(rr.name, rr.match_model, rr.match_department, rr.match_app_id): rr
            for rr in all_existing_rules
        }
        existing_by_name: dict[str, list[RoutingRule]] = {}
        for rr in all_existing_rules:
            existing_by_name.setdefault(rr.name, []).append(rr)
        incoming_name_counts: dict[str, int] = {}
        for rr_in in rules_list:
            if isinstance(rr_in, dict):
                rn = str(rr_in.get("name") or "").strip()
                if rn:
                    incoming_name_counts[rn] = incoming_name_counts.get(rn, 0) + 1

        for rr_in in rules_list:
            if not isinstance(rr_in, dict):
                continue
            rname = str(rr_in.get("name") or "").strip()
            raw_targets = rr_in.get("target_models")
            targets = [str(m).strip() for m in raw_targets if str(m).strip()] if isinstance(raw_targets, list) else []
            if not rname or not targets:
                continue
            rr_prio = _safe_int(rr_in.get("priority"), 10, f"routing_rules.{rname}.priority")
            rr_min_chars = max(0, _safe_int(rr_in.get("min_chars"), 0, f"routing_rules.{rname}.min_chars"))
            rr_app_id = _safe_int(rr_in.get("match_app_id"), 0, f"routing_rules.{rname}.match_app_id") if rr_in.get("match_app_id") is not None else None
            if rr_app_id is not None and rr_app_id <= 0:
                rr_app_id = None
            rr_model = str(rr_in.get("match_model") or "*")
            rr_dept = str(rr_in.get("match_department") or "")
            rkey = _rule_key(rname, rr_model, rr_dept, rr_app_id)
            summary["routing_rules_upserted"] += 1
            if not body.dry_run:
                cur_rr = existing_rules.get(rkey)
                # Fall back to single-rule-by-name upsert ONLY when unambiguous (unique in both DB & bundle)
                if cur_rr is None and incoming_name_counts.get(rname, 0) == 1 and len(existing_by_name.get(rname, [])) == 1:
                    cur_rr = existing_by_name[rname][0]
                if cur_rr is None:
                    new_rr = RoutingRule(
                        name=rname,
                        description=str(rr_in.get("description") or ""),
                        priority=rr_prio,
                        enabled=bool(rr_in.get("enabled", True)),
                        match_model=rr_model,
                        match_department=rr_dept,
                        match_app_id=rr_app_id,
                        min_chars=rr_min_chars,
                        require_tools=bool(rr_in.get("require_tools", False)),
                        require_media=bool(rr_in.get("require_media", False)),
                        target_models_json=json.dumps(targets, ensure_ascii=False),
                    )
                    db.add(new_rr)
                    existing_rules[rkey] = new_rr
                    existing_by_name.setdefault(rname, []).append(new_rr)
                else:
                    old_key = _rule_key(cur_rr.name, cur_rr.match_model, cur_rr.match_department, cur_rr.match_app_id)
                    if "description" in rr_in:
                        cur_rr.description = str(rr_in.get("description") or "")
                    cur_rr.priority = rr_prio
                    cur_rr.enabled = bool(rr_in.get("enabled", cur_rr.enabled))
                    cur_rr.match_model = rr_model
                    if "match_department" in rr_in:
                        cur_rr.match_department = rr_dept
                    if "match_app_id" in rr_in:
                        cur_rr.match_app_id = rr_app_id
                    cur_rr.min_chars = rr_min_chars
                    cur_rr.require_tools = bool(rr_in.get("require_tools", cur_rr.require_tools))
                    cur_rr.require_media = bool(rr_in.get("require_media", cur_rr.require_media))
                    cur_rr.target_models_json = json.dumps(targets, ensure_ascii=False)
                    if old_key != rkey:
                        existing_rules.pop(old_key, None)
                        existing_rules[rkey] = cur_rr

    # 3. Menus (upsert directories -> menus -> buttons in order so parent_code always resolves)
    existing_menus = {m.code: m for m in (await db.execute(select(MenuItem))).scalars().all()}
    menus_list = bundle.get("menus") if isinstance(bundle.get("menus"), list) else []
    _node_order = {"directory": 0, "menu": 1, "button": 2}
    menus_list = sorted(
        [m for m in menus_list if isinstance(m, dict)],
        key=lambda m: _node_order.get(str(m.get("node_type") or "menu").strip(), 1),
    )
    for m_in in menus_list:
        if not isinstance(m_in, dict):
            continue
        code = str(m_in.get("code") or "").strip()
        if not code or not _SAFE_MENU_CODE_RE.match(code):
            continue
        node_type = str(m_in.get("node_type") or "menu").strip()
        if node_type not in {"directory", "menu", "button"}:
            raise HTTPException(status_code=400, detail=f"菜单 {code} 的 node_type 不合法：{node_type}")
        route_type = str(m_in.get("route_type") or "builtin")
        if route_type not in {"builtin", "iframe", "external"}:
            route_type = "builtin"
        sort_order_val = _safe_int(m_in.get("sort_order"), 100, f"menus.{code}.sort_order")
        cur_m_pre = existing_menus.get(code)
        eff_node_type = cur_m_pre.node_type if cur_m_pre is not None else node_type
        validated_ext_url = _validate_menu_url(
            str(m_in.get("external_url") or ""),
            route_type if eff_node_type == "menu" else "builtin",
        )
        summary["menus_upserted"] += 1
        if not body.dry_run:
            pcode = m_in.get("parent_code")
            pid = existing_menus[pcode].id if (isinstance(pcode, str) and pcode in existing_menus) else None
            cur_m = existing_menus.get(code)
            perm_code = str(m_in.get("perm_code") or "").strip()
            if perm_code and not _SAFE_PERM_CODE_RE.match(perm_code):
                perm_code = ""
            if cur_m is None:
                resolved_pid: int | None = None
                if node_type == "directory":
                    resolved_pid = None
                    perm_code = ""
                elif pid is not None:
                    parent_obj = next((pm for pm in existing_menus.values() if pm.id == pid), None)
                    if parent_obj is not None and (
                        (node_type == "menu" and parent_obj.node_type == "directory")
                        or (node_type == "button" and parent_obj.node_type == "menu")
                    ):
                        resolved_pid = pid
                if node_type == "button" and resolved_pid is None:
                    continue
                new_m = MenuItem(
                    parent_id=resolved_pid,
                    code=code,
                    name=str(m_in.get("name") or code),
                    node_type=node_type,
                    route_type=route_type if node_type == "menu" else "builtin",
                    component_key=str(m_in.get("component_key") or ""),
                    external_url=validated_ext_url,
                    perm_code=perm_code,
                    icon=str(m_in.get("icon") or ""),
                    sort_order=sort_order_val,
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
                cur_m.sort_order = sort_order_val
                cur_m.visible = bool(m_in.get("visible", cur_m.visible))
                if "icon" in m_in:
                    cur_m.icon = str(m_in.get("icon") or "")
                if cur_m.code != "menu_rbac":
                    cur_m.enabled = bool(m_in.get("enabled", cur_m.enabled))
                if "parent_code" in m_in and cur_m.node_type != "directory":
                    if pid is None and cur_m.node_type != "button":
                        cur_m.parent_id = None
                    elif pid is not None and pid != cur_m.id:
                        parent_obj = next((pm for pm in existing_menus.values() if pm.id == pid), None)
                        valid_parent = (
                            parent_obj is not None
                            and (
                                (cur_m.node_type == "menu" and parent_obj.node_type == "directory")
                                or (cur_m.node_type == "button" and parent_obj.node_type == "menu")
                            )
                        )
                        if valid_parent:
                            # Guard against cycle
                            id_map = {pm.id: pm for pm in existing_menus.values()}
                            cursor = parent_obj
                            seen_ids = {cur_m.id}
                            has_cycle = False
                            while cursor is not None:
                                if cursor.id in seen_ids:
                                    has_cycle = True
                                    break
                                seen_ids.add(cursor.id)
                                cursor = id_map.get(cursor.parent_id) if cursor.parent_id is not None else None
                            if not has_cycle:
                                cur_m.parent_id = pid
                if not cur_m.is_system:
                    if cur_m.node_type == "menu":
                        cur_m.route_type = route_type
                        cur_m.component_key = str(m_in.get("component_key") or cur_m.component_key)
                        cur_m.external_url = validated_ext_url
                    if cur_m.node_type in {"menu", "button"} and perm_code:
                        cur_m.perm_code = perm_code
                if "description" in m_in:
                    cur_m.description = str(m_in.get("description") or "")

    # 4. Roles
    _, extra_codes = await get_all_menus_and_perm_codes(db)
    existing_roles = {r.code: r for r in (await db.execute(select(Role))).scalars().all()}
    changed_role_codes: set[str] = set()
    roles_list = bundle.get("roles") if isinstance(bundle.get("roles"), list) else []
    for r_in in roles_list:
        if not isinstance(r_in, dict):
            continue
        rcode = str(r_in.get("code") or "").strip().lower()
        if not rcode or rcode in RESERVED_SUPER_ROLE_CODES or not _SAFE_ROLE_CODE_RE.match(rcode):
            continue
        raw_perms = r_in.get("permissions") if isinstance(r_in.get("permissions"), list) else []
        dscope = r_in.get("data_scope") if r_in.get("data_scope") in {"all", "own"} else "all"
        has_wildcard = any(str(p).strip() == "*" for p in raw_perms)
        _assert_principal_dominates_role(principal, rcode, raw_perms, dscope, "导入")
        cur_r = existing_roles.get(rcode)
        if cur_r is not None:
            _assert_principal_dominates_role(
                principal,
                cur_r.code,
                _safe_json_loads(cur_r.permissions_json, []),
                cur_r.data_scope,
                "覆盖",
            )
        summary["roles_upserted"] += 1
        if not body.dry_run:
            perms = ["*"] if has_wildcard else expand_permissions(raw_perms, extra_codes)
            new_perms_json = json.dumps(perms, ensure_ascii=False)
            if cur_r is None:
                new_r = Role(
                    code=rcode,
                    name=str(r_in.get("name") or rcode),
                    description=str(r_in.get("description") or ""),
                    is_system=False,
                    data_scope=dscope,
                    permissions_json=new_perms_json,
                )
                db.add(new_r)
                existing_roles[rcode] = new_r
            else:
                if cur_r.data_scope != dscope or cur_r.permissions_json != new_perms_json:
                    changed_role_codes.add(rcode)
                cur_r.name = str(r_in.get("name") or cur_r.name)
                cur_r.description = str(r_in.get("description") or cur_r.description)
                cur_r.data_scope = dscope
                cur_r.permissions_json = new_perms_json

    if not body.dry_run:
        if changed_role_codes:
            await db.execute(
                update(AdminUser)
                .where(AdminUser.role.in_(changed_role_codes))
                .values(token_version=func.coalesce(AdminUser.token_version, 1) + 1)
            )
        try:
            await db.commit()
        except IntegrityError as exc:
            await db.rollback()
            raise HTTPException(status_code=409, detail="导入配置失败：存在冲突的唯一标识") from exc
        await plugin_manager.sync_from_db(db)
        await cluster_manager.broadcast_reload("plugins")
        await record_admin_audit(
            db,
            principal,
            action="config.import",
            resource_type="config",
            resource_name="JSON 配置快照",
            detail=f"plugins={summary['plugins_updated']}, prompts={summary['prompts_upserted']}, rules={summary['routing_rules_upserted']}, roles={summary['roles_upserted']}, menus={summary['menus_upserted']}",
            request=request,
        )
    return {"ok": True, "dry_run": body.dry_run, "summary": summary}


# ==================== EXTERNAL PLUGIN SOURCE EDITOR (plugins_ext/*.py) ====================

_SAFE_PLUGIN_FILENAME_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9_]{1,60}\.py$")


class ExternalPluginSourceRequest(BaseModel):
    code: str


# Backward-compatible export of explicitly prohibited modules (enforcement uses strict allowlist in plugin_loader)
_FORBIDDEN_PLUGIN_IMPORTS = {
    "os",
    "subprocess",
    "sys",
    "ctypes",
    "importlib",
    "shutil",
    "socket",
    "pathlib",
    "pickle",
    "marshal",
    "pty",
    "signal",
    "multiprocessing",
    "builtins",
    "urllib",
    "http",
    "httpx",
    "requests",
    "aiohttp",
    "sqlalchemy",
    "sqlite3",
    "webbrowser",
    "tempfile",
    "glob",
    "inspect",
    "io",
    "codecs",
    "runpy",
    "code",
    "importlib_metadata",
    "asyncio",
    "nt",
    "posix",
    "_io",
    "linecache",
    "platform",
}


def _validate_external_plugin_ast(code: str, filename: str) -> None:
    """Static AST security guard for Plugin IDE delegating to shared strict allowlist validator."""
    from app.core.plugin_loader import validate_external_plugin_ast

    try:
        validate_external_plugin_ast(code, filename)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/plugins/external-files", dependencies=[Depends(require_super_admin)])
async def list_external_plugin_files() -> list[dict[str, Any]]:
    target_dir = resolve_plugins_dir()
    target_dir.mkdir(parents=True, exist_ok=True)
    resolved_root = target_dir.resolve()
    files: list[dict[str, Any]] = []
    for py_file in sorted(target_dir.glob("*.py")):
        if py_file.name.startswith("_") or py_file.is_symlink() or py_file.resolve().parent != resolved_root:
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
    principal: AuthPrincipal = Depends(require_super_admin),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    if not _SAFE_PLUGIN_FILENAME_RE.match(filename):
        raise HTTPException(status_code=400, detail="文件名不合法（仅允许字母开头、字母数字下划线 + .py 后缀）")
    if not body.code or not body.code.strip():
        raise HTTPException(status_code=400, detail="插件代码不能为空")
    if len(body.code.encode("utf-8")) > 262144:
        raise HTTPException(status_code=400, detail="插件代码体积超出 256 KB 上限")
    _validate_external_plugin_ast(body.code, filename)

    target_dir = resolve_plugins_dir()
    target_dir.mkdir(parents=True, exist_ok=True)
    target_file = target_dir / filename
    if target_file.is_symlink() or target_file.resolve().parent != target_dir.resolve():
        raise HTTPException(status_code=400, detail="非法插件文件路径（禁止越界符号链接）")

    existed_before = target_file.exists()
    prev_content = target_file.read_text(encoding="utf-8") if existed_before else None
    target_file.write_text(body.code, encoding="utf-8")

    reload_res = load_external_plugins()
    file_errs = [e for e in (reload_res.get("errors") or []) if e.get("file") == filename]
    if file_errs:
        # Roll back broken plugin file so disk & runtime stay consistent
        if existed_before and prev_content is not None:
            target_file.write_text(prev_content, encoding="utf-8")
        else:
            target_file.unlink(missing_ok=True)
        load_external_plugins()
        await plugin_manager.sync_from_db(db)
        raise HTTPException(
            status_code=400,
            detail=f"插件加载失败，已自动回滚：{file_errs[0].get('error', '未知错误')}",
        )

    from app.db.models import ExternalPluginSource

    src_row = await db.get(ExternalPluginSource, filename)
    if src_row is None:
        db.add(ExternalPluginSource(filename=filename, code=body.code, updated_by=principal.username))
    else:
        src_row.code = body.code
        src_row.updated_by = principal.username
    await db.commit()
    await plugin_manager.sync_from_db(db)
    await cluster_manager.broadcast_reload("external_plugins", {"filename": filename})
    await record_admin_audit(
        db, principal, action="plugin_ide.save", resource_type="plugin", resource_name=filename, request=request
    )
    return {"ok": True, "filename": filename, "reload": reload_res}


@router.delete("/plugins/external-files/{filename}")
async def delete_external_plugin_file(
    filename: str,
    request: Request,
    principal: AuthPrincipal = Depends(require_super_admin),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    if not _SAFE_PLUGIN_FILENAME_RE.match(filename):
        raise HTTPException(status_code=400, detail="文件名不合法")
    target_dir = resolve_plugins_dir()
    target_file = target_dir / filename
    if target_file.is_symlink() or target_file.resolve().parent != target_dir.resolve():
        raise HTTPException(status_code=400, detail="非法插件文件路径（禁止越界符号链接）")
    if not target_file.exists():
        raise HTTPException(status_code=404, detail="外部插件文件不存在")

    before_ext = {p.name for p in plugin_manager.all_plugins() if plugin_manager.is_external(p.name)}
    target_file.unlink()
    reload_res = load_external_plugins()
    after_ext = {p.name for p in plugin_manager.all_plugins() if plugin_manager.is_external(p.name)}
    removed_names = before_ext - after_ext
    from app.db.models import ExternalPluginSource

    await db.execute(delete(ExternalPluginSource).where(ExternalPluginSource.filename == filename))
    if removed_names:
        await db.execute(delete(KeyPluginOverride).where(KeyPluginOverride.plugin_name.in_(removed_names)))
        await db.execute(delete(PluginConfig).where(PluginConfig.name.in_(removed_names)))
    await db.commit()
    await plugin_manager.sync_from_db(db)
    await cluster_manager.broadcast_reload("external_plugins", {"deleted": filename})
    await record_admin_audit(
        db, principal, action="plugin_ide.delete", resource_type="plugin", resource_name=filename, request=request
    )
    return {"ok": True, "deleted": filename, "removed_plugins": sorted(removed_names), "reload": reload_res}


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
            "code": "rpm_limit_exceeded",
            "http_status": 429,
            "source": "gateway",
            "plugin": "rate_limit",
            "retryable": True,
            "message": "触发 RPM 每分钟请求数滑动窗口限流",
            "suggestion": "遵循响应头 Retry-After 秒数退避重试，或在应用模型授权中调高 RPM 上限",
            "customized": False,
        },
        {
            "code": "tpm_limit_exceeded",
            "http_status": 429,
            "source": "gateway",
            "plugin": "rate_limit",
            "retryable": True,
            "message": "触发 TPM 每分钟 Token 吞吐量滑动窗口限流",
            "suggestion": "遵循响应头 Retry-After 秒数退避重试、精简上下文或调高 TPM 上限",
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
            "code": "prompt_injection_blocked",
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


# ==================== MAINTENANCE & LOG STORAGE SETTINGS (MODULAR SUB-ROUTER) ====================
from app.api.admin_maintenance import maintenance_router

router.include_router(maintenance_router)


# ==================== MODEL SUNSET NOTIFICATIONS & SMTP SETTINGS ====================


class SmtpConfigUpdateRequest(BaseModel):
    enabled: bool = False
    host: str = ""
    port: int = 587
    username: str = ""
    password: str | None = None
    from_email: str = ""
    use_tls: bool = True
    use_ssl: bool = False
    extra_recipients: str = ""


class SmtpTestRequest(BaseModel):
    to_email: str = ""


@router.post("/models/{model_id}/sunset-notify")
async def trigger_model_sunset_notify(
    model_id: int,
    request: Request,
    principal: AuthPrincipal = Depends(require_perm("models:write")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """立即向所有用户发送指定模型的下线预警（邮件 + 站内通知）"""
    result = await db.execute(
        select(ProviderModel)
        .options(selectinload(ProviderModel.provider))
        .where(ProviderModel.id == model_id)
    )
    pm = result.scalar_one_or_none()
    if pm is None:
        raise HTTPException(status_code=404, detail="模型不存在")
    if pm.sunset_at is None:
        raise HTTPException(status_code=400, detail="该模型尚未设置计划下线时间")
    summary = await dispatch_model_sunset_notification(db, pm, phase="upcoming")
    await record_admin_audit(
        db,
        principal,
        action="model.sunset_notify_manual",
        resource_type="model",
        resource_name=pm.model_name,
        detail=f"channels={summary['channels']}, email={summary['email_sent']} ({len(summary['email_recipients'])}人)",
        request=request,
    )
    return {"ok": True, **summary}


@router.post("/notifications/check-sunsets")
async def run_sunset_check_now(
    principal: AuthPrincipal = Depends(require_perm("models:write")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """立即执行一次模型下线巡检并派发到期预警/自动停用"""
    return await check_and_dispatch_model_sunsets(db)


@router.get("/notifications")
async def list_in_app_notifications(
    limit: int = Query(default=40, ge=1, le=100),
    principal: AuthPrincipal = Depends(get_current_principal),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """获取当前用户的站内通知列表、未读数以及即将下线的模型预告"""
    uname = principal.username or "admin"
    rows = (
        await db.execute(
            select(InAppNotification)
            .where(or_(InAppNotification.recipient_username == "*", InAppNotification.recipient_username == uname))
            .order_by(desc(InAppNotification.id))
            .limit(limit)
        )
    ).scalars().all()
    notif_ids = [r.id for r in rows]
    read_ids: set[int] = set()
    if notif_ids:
        read_ids = set(
            (
                await db.execute(
                    select(NotificationRead.notification_id).where(
                        NotificationRead.username == uname,
                        NotificationRead.notification_id.in_(notif_ids),
                    )
                )
            )
            .scalars()
            .all()
        )
    items = [
        {
            "id": r.id,
            "title": r.title,
            "content": r.content,
            "level": r.level,
            "category": r.category,
            "related_model": r.related_model,
            "is_read": r.id in read_ids,
            "created_at": r.created_at.isoformat() if r.created_at else None,
        }
        for r in rows
    ]
    read_subq = select(NotificationRead.notification_id).where(NotificationRead.username == uname)
    unread_count = int(
        (
            await db.scalar(
                select(func.count(InAppNotification.id)).where(
                    or_(InAppNotification.recipient_username == "*", InAppNotification.recipient_username == uname),
                    InAppNotification.id.not_in(read_subq),
                )
            )
        )
        or 0
    )

    # Also return upcoming sunset models for quick overview banner (only for enabled providers)
    now = datetime.now(timezone.utc)
    sunset_models = (
        await db.execute(
            select(ProviderModel)
            .join(Provider, ProviderModel.provider_id == Provider.id)
            .options(selectinload(ProviderModel.provider))
            .where(
                Provider.enabled.is_(True),
                ProviderModel.enabled.is_(True),
                ProviderModel.sunset_at.is_not(None),
            )
            .order_by(ProviderModel.sunset_at)
        )
    ).scalars().all()
    upcoming = []
    for pm in sunset_models:
        s_at = pm.sunset_at
        if s_at is None:
            continue
        if s_at.tzinfo is None:
            s_at = s_at.replace(tzinfo=timezone.utc)
        hours_left = round((s_at - now).total_seconds() / 3600, 1)
        upcoming.append(
            {
                "model_id": pm.id,
                "model_name": pm.model_name,
                "provider_name": pm.provider.name if pm.provider else "",
                "sunset_at": s_at.isoformat(),
                "hours_left": hours_left,
                "notice_hours": int(pm.sunset_notice_hours or 24),
                "replacement_model": pm.sunset_replacement_model or "",
                "note": pm.sunset_note or "",
                "notified": pm.sunset_notified_at is not None,
            }
        )

    return {"items": items, "unread_count": unread_count, "upcoming_sunsets": upcoming}


@router.post("/notifications/{notif_id}/read")
async def mark_notification_read(
    notif_id: int,
    principal: AuthPrincipal = Depends(get_current_principal),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    uname = principal.username or "admin"
    notif = await db.get(InAppNotification, notif_id)
    if notif is None or notif.recipient_username not in {"*", uname}:
        raise HTTPException(status_code=404, detail="通知不存在")
    exists = (
        await db.execute(
            select(NotificationRead).where(
                NotificationRead.notification_id == notif_id,
                NotificationRead.username == uname,
            )
        )
    ).scalar_one_or_none()
    if exists is None:
        db.add(NotificationRead(notification_id=notif_id, username=uname))
        try:
            await db.commit()
        except IntegrityError:
            await db.rollback()
    return {"ok": True, "id": notif_id}


@router.post("/notifications/read-all")
async def mark_all_notifications_read(
    principal: AuthPrincipal = Depends(get_current_principal),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    uname = principal.username or "admin"
    all_ids = list(
        (
            await db.execute(
                select(InAppNotification.id).where(
                    or_(InAppNotification.recipient_username == "*", InAppNotification.recipient_username == uname)
                )
            )
        )
        .scalars()
        .all()
    )
    if all_ids:
        existing = set(
            (
                await db.execute(
                    select(NotificationRead.notification_id).where(
                        NotificationRead.username == uname,
                        NotificationRead.notification_id.in_(all_ids),
                    )
                )
            )
            .scalars()
            .all()
        )
        for nid in all_ids:
            if nid not in existing:
                db.add(NotificationRead(notification_id=nid, username=uname))
        try:
            await db.commit()
        except IntegrityError:
            await db.rollback()
    return {"ok": True, "marked": len(all_ids)}


@router.get("/settings/smtp")
async def get_smtp_settings(
    principal: AuthPrincipal = Depends(require_perm("models:write")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    if not principal.is_super_admin and principal.data_scope != "all":
        raise HTTPException(status_code=403, detail="权限不足：仅全局数据视野管理员可查看 SMTP 配置")
    cfg = await load_smtp_config(db, mask_password=True)
    recipients = await collect_all_recipient_emails(db, str(cfg.get("extra_recipients") or ""))
    return {**cfg, "recipient_count": len(recipients), "recipient_preview": recipients[:10]}


@router.put("/settings/smtp")
async def update_smtp_settings(
    body: SmtpConfigUpdateRequest,
    request: Request,
    principal: AuthPrincipal = Depends(require_perm("models:write")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    if not principal.is_super_admin and principal.data_scope != "all":
        raise HTTPException(status_code=403, detail="权限不足：仅全局数据视野管理员可修改 SMTP 配置")
    cfg = await save_smtp_config(db, body.model_dump())
    recipients = await collect_all_recipient_emails(db, str(cfg.get("extra_recipients") or ""))
    await record_admin_audit(
        db,
        principal,
        action="settings.smtp_update",
        resource_type="config",
        resource_name=cfg.get("host") or "smtp",
        detail=f"enabled={cfg.get('enabled')}, port={cfg.get('port')}, recipients={len(recipients)}",
        request=request,
    )
    return {**cfg, "recipient_count": len(recipients), "recipient_preview": recipients[:10]}


@router.post("/settings/smtp/test")
async def test_smtp_settings(
    body: SmtpTestRequest,
    request: Request,
    principal: AuthPrincipal = Depends(require_perm("models:write")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    if not principal.is_super_admin and principal.data_scope != "all":
        raise HTTPException(status_code=403, detail="权限不足：仅全局数据视野管理员可测试 SMTP 配置")
    to_email = body.to_email.strip()
    if to_email:
        to_email = _validate_optional_email(to_email)
        recipients = [to_email]
    else:
        raise HTTPException(status_code=400, detail="请指定测试收件人邮箱 (to_email)，避免向全平台用户群发测试邮件")
    ok, detail = await send_email_via_smtp(
        db,
        recipients,
        subject="[OmniGate] 邮件通知通道连通性测试",
        text_body="这是一封来自 OmniGate AI 模型代理网关的测试邮件，说明您的 SMTP 邮件通道配置成功。",
        html_body="<p>这是一封来自 <strong>OmniGate AI 模型代理网关</strong> 的测试邮件，说明您的 SMTP 邮件通道配置成功。</p>",
    )
    await record_admin_audit(
        db,
        principal,
        action="settings.smtp_test",
        resource_type="config",
        resource_name=recipients[0],
        detail=f"ok={ok}, detail={str(detail)[:160]}",
        request=request,
    )
    return {"ok": ok, "detail": detail, "recipients": recipients}


# ==================== ASYNC MULTIMODAL PROTOCOLS, BATCH SKU & TASK GOVERNANCE ====================


@router.get("/async-protocols/presets", dependencies=[Depends(require_perm("models:read"))])
async def list_async_protocol_presets() -> dict[str, Any]:
    """返回所有内置异步视频/多模态协议预设、SKU 家族模板与默认字段提取规则。"""
    return {
        "presets": get_async_protocol_presets(),
        "sku_families": SKU_FAMILY_TEMPLATES,
        "default_extractors": DEFAULT_EXTRACTORS,
        "default_status_map": DEFAULT_STATUS_MAP,
    }


@router.post("/async-protocols/simulate", dependencies=[Depends(require_perm("models:read"))])
async def simulate_async_protocol(body: AsyncProtocolSimulateRequest) -> dict[str, Any]:
    """零上游请求仿真：校验异步协议配置并预览提交/轮询字段提取、Passthrough ID 重写与 URL 解析。"""
    try:
        validated = validate_execution_config(body.execution_config)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=f"异步协议配置校验失败：{exc}") from exc

    merged = merge_preset_execution_config(validated if validated else body.execution_config)
    submit_extracted = extract_async_fields(
        body.sample_submit_response or {},
        merged,
        request_json=body.sample_request or {},
    )
    poll_extracted = extract_async_fields(
        body.sample_poll_response or {},
        merged,
        request_json=body.sample_request or {},
    )
    sample_gw_task_id = "og_task_sim00000000000000000000"
    tid_paths = (merged.get("extractors") or {}).get("task_id") or DEFAULT_EXTRACTORS["task_id"]
    passthrough_submit_preview = (
        rewrite_task_id_in_payload(body.sample_submit_response, sample_gw_task_id, tid_paths)
        if body.sample_submit_response
        else {}
    )
    passthrough_poll_preview = (
        rewrite_task_id_in_payload(body.sample_poll_response, sample_gw_task_id, tid_paths)
        if body.sample_poll_response
        else {}
    )

    sample_up_tid = submit_extracted.get("task_id") or "up_task_demo_123"
    sample_file_id = poll_extracted.get("file_id") or "file_demo_456"
    resolved_urls: dict[str, str] = {}
    if body.base_url.strip():
        from app.core.providers import resolve_lifecycle_url

        probe_prov = Provider(name="_sim", adapter_type="custom_openai", base_url=body.base_url.strip())
        probe_adapter = provider_registry.get("custom_openai")
        for stage in ("submit", "poll", "cancel", "content"):
            url_tpl = str((merged.get(stage) or {}).get("url") or "").strip()
            if not url_tpl:
                resolved_urls[stage] = ""
                continue
            try:
                resolved_urls[stage] = resolve_lifecycle_url(
                    probe_adapter,
                    probe_prov,
                    url_tpl,
                    "videos",
                    upstream_model=body.upstream_model or "viduq1",
                    task_id=sample_up_tid,
                    file_id=sample_file_id,
                    allow_task_placeholders=(stage != "submit"),
                )
            except ValueError as exc:
                resolved_urls[stage] = f"ERROR: {exc}"

    poll_body_preview = render_body_template(
        (merged.get("poll") or {}).get("body_template"),
        {"task_id": sample_up_tid, "model": body.upstream_model or "viduq1"},
    )
    cancel_body_preview = render_body_template(
        (merged.get("cancel") or {}).get("body_template"),
        {"task_id": sample_up_tid, "model": body.upstream_model or "viduq1"},
    )
    return {
        "valid": True,
        "merged_config": merged,
        "submit_extracted": submit_extracted,
        "poll_extracted": poll_extracted,
        "passthrough_submit_preview": passthrough_submit_preview,
        "passthrough_poll_preview": passthrough_poll_preview,
        "resolved_urls": resolved_urls,
        "poll_body_preview": poll_body_preview,
        "cancel_body_preview": cancel_body_preview,
    }


@router.post("/models/batch-sku", dependencies=[Depends(require_perm("models:write"))])
async def batch_create_capability_skus(
    body: BatchSkuCreateRequest,
    request: Request,
    principal: AuthPrincipal = Depends(get_current_principal),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """一键按能力家族模板或自定义列表批量创建多个独立模型 SKU（Option A：独立 ProviderModel 行）。"""
    p = await _load_provider_full(db, body.provider_id)
    if body.bound_key_id is not None and not any(k.id == body.bound_key_id for k in p.api_keys):
        raise HTTPException(status_code=400, detail="所绑定的 API Key 不属于该供应商")

    raw_items: list[dict[str, Any]] = []
    if body.skus:
        raw_items = [item.model_dump() for item in body.skus]
    elif body.family_template_id.strip():
        tpl = SKU_FAMILY_TEMPLATE_MAP.get(body.family_template_id.strip())
        if tpl is None:
            raise HTTPException(status_code=404, detail=f"未找到能力 SKU 家族模板：{body.family_template_id}")
        raw_items = [dict(s) for s in tpl.get("skus", [])]
    else:
        raise HTTPException(status_code=400, detail="请指定 family_template_id 或提供非空 skus 列表")

    try:
        base_b_mode, base_b_cfg = validate_billing_config(body.billing_mode, body.billing_config)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=f"默认计费规则校验失败：{exc}") from exc

    existing_names = {
        m.model_name
        for m in (
            await db.execute(select(ProviderModel).where(ProviderModel.provider_id == body.provider_id))
        ).scalars().all()
    }
    prefix = (body.model_prefix or "").strip()
    created_ids: list[int] = []
    created_names: list[str] = []
    skipped_names: list[str] = []

    for item in raw_items:
        base_name = str(item.get("model_name") or "").strip()
        if not base_name:
            continue
        mname = f"{prefix}{base_name}" if prefix else base_name
        if mname in existing_names or mname in created_names:
            skipped_names.append(mname)
            continue

        up_model = (body.upstream_model_override or "").strip() or str(item.get("upstream_model") or "").strip() or mname
        ep_override = await _validate_model_endpoint_override(
            str(item.get("upstream_endpoint_override") or ""),
            provider=p,
            upstream_model=up_model,
        )

        item_b_mode = item.get("billing_mode") or base_b_mode
        item_b_cfg = item.get("billing_config") if item.get("billing_config") is not None else base_b_cfg
        try:
            v_b_mode, v_b_cfg = validate_billing_config(item_b_mode, item_b_cfg)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=f"SKU '{mname}' 计费配置校验失败：{exc}") from exc

        merged_exec_input: dict[str, Any] = {}
        if isinstance(item.get("execution_config"), dict):
            merged_exec_input.update(item["execution_config"])
        if isinstance(body.execution_config_override, dict) and body.execution_config_override:
            for k, v in body.execution_config_override.items():
                if k in {"submit", "poll", "cancel", "content"} and isinstance(v, dict) and isinstance(merged_exec_input.get(k), dict):
                    merged_exec_input[k] = {**merged_exec_input[k], **v}
                else:
                    merged_exec_input[k] = v
        try:
            v_exec = await validate_execution_config_async(merged_exec_input, provider=p, upstream_model=up_model)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=f"SKU '{mname}' 异步配置校验失败：{exc}") from exc

        in_mods = item.get("input_modalities") or ["text"]
        out_mods = item.get("output_modalities") or ["video"]
        is_free = bool(item.get("is_always_free", False))
        pm = ProviderModel(
            provider_id=body.provider_id,
            model_name=mname,
            upstream_model=up_model,
            upstream_endpoint_override=ep_override,
            bound_key_id=body.bound_key_id,
            fallback_to_backup_keys=body.fallback_to_backup_keys,
            priority=int(item.get("priority", 1) or 1),
            billing_mode=v_b_mode,
            billing_config_json=json.dumps(v_b_cfg, ensure_ascii=False),
            execution_config_json=json.dumps(v_exec, ensure_ascii=False),
            is_always_free=is_free,
            price_in_per_1m=0.0 if is_free else 2.0,
            price_out_per_1m=0.0 if is_free else 8.0,
            input_modalities=",".join(str(x).strip() for x in in_mods if str(x).strip()) or "text",
            output_modalities=",".join(str(x).strip() for x in out_mods if str(x).strip()) or "video",
            capabilities_json="[]",
            enabled=bool(item.get("enabled", True)),
        )
        db.add(pm)
        await db.flush()
        created_ids.append(pm.id)
        created_names.append(mname)

    try:
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise HTTPException(status_code=409, detail="批量创建 SKU 失败：存在重复模型名称") from exc

    created_models: list[dict[str, Any]] = []
    if created_ids:
        rows = (
            await db.execute(
                select(ProviderModel)
                .options(
                    selectinload(ProviderModel.provider).selectinload(Provider.api_keys),
                    selectinload(ProviderModel.bound_key),
                )
                .where(ProviderModel.id.in_(created_ids))
                .order_by(ProviderModel.id)
            )
        ).scalars().all()
        created_models = [_model_to_dict(m) for m in rows]
        await record_admin_audit(
            db,
            principal,
            action="model.batch_sku_create",
            resource_type="model",
            resource_name=p.name,
            detail=f"template={body.family_template_id or 'custom'}, created={len(created_names)}, skipped={len(skipped_names)}",
            request=request,
        )

    return {
        "ok": True,
        "provider_id": body.provider_id,
        "family_template_id": body.family_template_id,
        "created_count": len(created_models),
        "skipped": skipped_names,
        "created": created_models,
    }


async def _visible_app_id_map(db: AsyncSession, principal: AuthPrincipal) -> tuple[set[int] | None, dict[int, str]]:
    vks = list((await db.execute(select(VirtualKey))).scalars().all())
    name_map = {vk.id: vk.name for vk in vks}
    if principal.is_super_admin or principal.data_scope == "all":
        return None, name_map
    allowed_ids = {vk.id for vk in vks if principal.can_access_app(vk)}
    return allowed_ids, name_map


@router.get("/async-tasks")
async def list_async_tasks(
    status: str = Query(default="all"),
    capability: str = Query(default=""),
    model: str = Query(default=""),
    q: str = Query(default=""),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    principal: AuthPrincipal = Depends(require_perm("logs:read")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """查询异步多模态任务台账（遵守 RBAC data_scope 隔离）与实时预扣/结算汇总。"""
    allowed_app_ids, app_name_map = await _visible_app_id_map(db, principal)
    if allowed_app_ids is not None and not allowed_app_ids:
        return {
            "items": [],
            "total": 0,
            "limit": limit,
            "offset": offset,
            "summary": {
                "queued": 0,
                "running": 0,
                "succeeded": 0,
                "failed": 0,
                "canceled": 0,
                "expired": 0,
                "total_reserved_cny": 0.0,
                "total_settled_cny": 0.0,
            },
        }

    scope_filters: list[Any] = []
    if allowed_app_ids is not None:
        scope_filters.append(GatewayTask.app_key_id.in_(allowed_app_ids))

    filters: list[Any] = list(scope_filters)
    if status and status != "all":
        filters.append(GatewayTask.status == status.strip().lower())
    if capability.strip():
        filters.append(GatewayTask.capability == capability.strip().lower())
    if model.strip():
        filters.append(GatewayTask.logical_model == model.strip())
    if q.strip():
        escaped_q = q.strip().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        like_pat = f"%{escaped_q}%"
        filters.append(
            or_(
                GatewayTask.task_id.ilike(like_pat, escape="\\"),
                GatewayTask.request_id.ilike(like_pat, escape="\\"),
                GatewayTask.upstream_task_id.ilike(like_pat, escape="\\"),
                GatewayTask.logical_model.ilike(like_pat, escape="\\"),
                GatewayTask.provider_name.ilike(like_pat, escape="\\"),
                GatewayTask.department.ilike(like_pat, escape="\\"),
                GatewayTask.caller_user.ilike(like_pat, escape="\\"),
            )
        )

    total = int((await db.scalar(select(func.count(GatewayTask.id)).where(*filters))) or 0)
    rows = (
        await db.execute(
            select(GatewayTask)
            .where(*filters)
            .order_by(desc(GatewayTask.id))
            .offset(offset)
            .limit(limit)
        )
    ).scalars().all()

    status_counts = {s: 0 for s in ("queued", "running", "succeeded", "failed", "canceled", "expired")}
    sc_rows = (
        await db.execute(
            select(GatewayTask.status, func.count(GatewayTask.id))
            .where(*scope_filters)
            .group_by(GatewayTask.status)
        )
    ).all()
    for st, cnt in sc_rows:
        if st in status_counts:
            status_counts[st] = int(cnt or 0)

    total_reserved = float(
        (
            await db.scalar(
                select(func.coalesce(func.sum(GatewayTask.reserved_cny), 0.0)).where(
                    *scope_filters, GatewayTask.billing_status == "reserved"
                )
            )
        )
        or 0.0
    )
    total_settled = float(
        (
            await db.scalar(
                select(func.coalesce(func.sum(GatewayTask.final_cost_cny), 0.0)).where(
                    *scope_filters, GatewayTask.billing_status == "settled"
                )
            )
        )
        or 0.0
    )

    return {
        "items": [
            serialize_gateway_task_admin(r, app_name=app_name_map.get(r.app_key_id, ""))
            for r in rows
        ],
        "total": total,
        "limit": limit,
        "offset": offset,
        "summary": {
            **status_counts,
            "total_reserved_cny": round(total_reserved, 6),
            "total_settled_cny": round(total_settled, 6),
        },
    }


@router.post("/async-tasks/reconcile-active")
async def admin_reconcile_active_async_tasks(
    request: Request,
    principal: AuthPrincipal = Depends(require_perm("models:write")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """批量立即向绑定上游对账最近 20 条进行中（queued/running）异步任务并在到达终态时完成 CAS 结算。"""
    allowed_app_ids, _ = await _visible_app_id_map(db, principal)
    if allowed_app_ids is not None and not allowed_app_ids:
        return {
            "ok": True,
            "reconciled": 0,
            "settled": 0,
            "still_active": 0,
            "failed_errors": [],
        }

    filters: list[Any] = [GatewayTask.status.in_(["queued", "running"])]
    if allowed_app_ids is not None:
        filters.append(GatewayTask.app_key_id.in_(allowed_app_ids))

    task_ids = [
        str(row[0])
        for row in (
            await db.execute(
                select(GatewayTask.task_id)
                .where(*filters)
                .order_by(desc(GatewayTask.id))
                .limit(20)
            )
        ).all()
    ]

    reconciled = 0
    settled = 0
    still_active = 0
    failed_errors: list[str] = []

    for tid in task_ids:
        try:
            res = await poll_gateway_task(db, tid, is_admin=True, force_upstream=True)
            reconciled += 1
            cur_status = str((res or {}).get("status") or "").strip().lower()
            if cur_status in TERMINAL_TASK_STATUSES:
                settled += 1
            else:
                still_active += 1
        except Exception as exc:
            if not isinstance(exc, HTTPException):
                await db.rollback()
            err_detail = exc.detail if isinstance(exc, HTTPException) else str(exc)
            failed_errors.append(f"{tid}: {err_detail}")

    await record_admin_audit(
        db,
        principal,
        action="async_task.reconcile_active",
        resource_type="async_task",
        resource_name="active_batch",
        detail=f"reconciled={reconciled}, settled={settled}, still_active={still_active}, errors={len(failed_errors)}",
        request=request,
    )
    return {
        "ok": True,
        "reconciled": reconciled,
        "settled": settled,
        "still_active": still_active,
        "failed_errors": failed_errors,
    }


@router.post("/async-tasks/{task_id}/reconcile")
async def admin_reconcile_async_task(
    task_id: str,
    request: Request,
    principal: AuthPrincipal = Depends(require_perm("models:write")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """手动立即向绑定上游同步一次异步任务状态并在到达终态时完成 CAS 结算。"""
    allowed_app_ids, app_name_map = await _visible_app_id_map(db, principal)
    task = (await db.execute(select(GatewayTask).where(GatewayTask.task_id == task_id))).scalar_one_or_none()
    if task is None:
        raise HTTPException(status_code=404, detail="异步任务不存在")
    if allowed_app_ids is not None and task.app_key_id not in allowed_app_ids:
        raise HTTPException(status_code=403, detail="权限不足：当前数据范围无权操作该异步任务")

    await poll_gateway_task(db, task_id, is_admin=True, force_upstream=True)
    refreshed = (await db.execute(select(GatewayTask).where(GatewayTask.task_id == task_id))).scalar_one()
    await record_admin_audit(
        db,
        principal,
        action="async_task.reconcile",
        resource_type="async_task",
        resource_name=task_id,
        detail=f"status={refreshed.status}, billing={refreshed.billing_status}, cost=¥{refreshed.final_cost_cny:.6f}",
        request=request,
    )
    return serialize_gateway_task_admin(refreshed, app_name=app_name_map.get(refreshed.app_key_id, ""))


@router.post("/async-tasks/{task_id}/cancel")
async def admin_cancel_async_task(
    task_id: str,
    request: Request,
    principal: AuthPrincipal = Depends(require_perm("models:write")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """管理员强制取消异步任务并原子释放预冻结预算。"""
    allowed_app_ids, app_name_map = await _visible_app_id_map(db, principal)
    task = (await db.execute(select(GatewayTask).where(GatewayTask.task_id == task_id))).scalar_one_or_none()
    if task is None:
        raise HTTPException(status_code=404, detail="异步任务不存在")
    if allowed_app_ids is not None and task.app_key_id not in allowed_app_ids:
        raise HTTPException(status_code=403, detail="权限不足：当前数据范围无权取消该异步任务")

    await cancel_gateway_task(
        db,
        task_id,
        is_admin=True,
        reason=f"canceled by admin {principal.username}",
    )
    refreshed = (await db.execute(select(GatewayTask).where(GatewayTask.task_id == task_id))).scalar_one()
    await record_admin_audit(
        db,
        principal,
        action="async_task.cancel",
        resource_type="async_task",
        resource_name=task_id,
        detail=f"status={refreshed.status}, billing={refreshed.billing_status}",
        request=request,
    )
    return serialize_gateway_task_admin(refreshed, app_name=app_name_map.get(refreshed.app_key_id, ""))
