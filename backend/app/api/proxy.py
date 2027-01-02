from __future__ import annotations

import asyncio
import json
import time
from collections.abc import AsyncGenerator
from typing import Any
from urllib.parse import quote

from fastapi import APIRouter, Depends, Header, Request
from fastapi.responses import JSONResponse, StreamingResponse
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.config import settings
from app.core.errors import build_error_payload, build_openai_error_response
from app.core.plugin_engine import PluginBlockError, PluginContext, plugin_manager
from app.core.security import AuthPrincipal, extract_client_ip, hash_app_key, require_perm
from app.core.providers import provider_registry
from app.core.upstream import (
    UpstreamError,
    execute_non_stream_with_fallback,
    execute_stream_with_fallback,
)
from app.db.database import AsyncSessionLocal, get_db
from app.db.models import Provider, ProviderModel, utc_now
from app.plugins import auth_quota_plugin
from app.schemas.api_schemas import ChatCompletionRequest, PlaygroundChatRequest

router = APIRouter()
_DETACHED_FINALIZE_TASKS: set[asyncio.Task[Any]] = set()


async def _run_stream_after_response(ctx: PluginContext, *, release_after: bool = False) -> None:
    """Run post-response plugins (billing/audit/cache) on a dedicated AsyncSession.

    FastAPI closes ``Depends(get_db)`` as soon as a route returns ``StreamingResponse``,
    so streaming generators must never reuse the route's request-scoped session.
    """
    try:
        async with AsyncSessionLocal() as stream_db:
            ctx.db = stream_db
            await plugin_manager.run_after_response(ctx)
    finally:
        if release_after:
            auth_quota_plugin.release_for_ctx(ctx)


def _extract_client_ip(request: Request) -> str:
    return extract_client_ip(request)


def _safe_header_val(val: str) -> str:
    try:
        val.encode("latin-1")
        return val
    except UnicodeEncodeError:
        return quote(val, safe="-_.~/:")


def _extract_bearer(authorization: str | None) -> str:
    if not authorization:
        return ""
    parts = authorization.strip().split(" ", 1)
    if len(parts) == 2 and parts[0].lower() == "bearer":
        return parts[1].strip()
    return authorization.strip()


def _openai_error(
    status_code: int,
    code: str,
    message: str,
    *,
    request_id: str | None = None,
    source: str = "gateway",
    retry_after: int | None = None,
) -> JSONResponse:
    return build_openai_error_response(
        status_code=status_code,
        code=code,
        message=message,
        request_id=request_id,
        source=source,
        retry_after=retry_after,
    )


@router.get("/v1/models")
async def list_models(
    request: Request,
    authorization: str | None = Header(default=None),
    x_api_key: str | None = Header(default=None, alias="x-api-key"),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    from app.plugins.auth_quota import _is_ip_allowed

    api_key = (x_api_key or "").strip() or _extract_bearer(authorization)
    vk = None
    allowed_regions: set[str] | None = None
    if api_key:
        from app.db.models import VirtualKey

        if api_key.startswith("sha256:"):
            return _openai_error(401, "invalid_api_key", "无效的 App Key 格式")
        key_h = hash_app_key(api_key)
        vk_res = await db.execute(
            select(VirtualKey)
            .options(selectinload(VirtualKey.model_grants))
            .where(
                or_(
                    VirtualKey.key_hash == key_h,
                    VirtualKey.secondary_key_hash == key_h,
                    VirtualKey.key_value == api_key,
                    VirtualKey.key_value == f"sha256:{key_h}",
                )
            )
        )
        vk = vk_res.scalar_one_or_none()
        if vk is None:
            return _openai_error(401, "invalid_api_key", "无效的 App Key")
        is_primary_m = (vk.key_hash and vk.key_hash == key_h) or vk.key_value == api_key
        if not is_primary_m and getattr(vk, "secondary_key_hash", "") == key_h:
            sec_exp = getattr(vk, "secondary_key_expires_at", None)
            now_dt = utc_now()
            if sec_exp is None:
                return _openai_error(401, "secondary_key_expired", "旧 App Key 已失效")
            if sec_exp.tzinfo is None:
                sec_exp = sec_exp.replace(tzinfo=now_dt.tzinfo)
            if sec_exp <= now_dt:
                return _openai_error(401, "secondary_key_expired", "旧 App Key 宽限期已过")
        if not vk.active:
            return _openai_error(401, "key_disabled", "该 App Key 已被停用")
        if vk.expires_at is not None:
            exp = vk.expires_at
            now_dt = utc_now()
            if exp.tzinfo is None:
                exp = exp.replace(tzinfo=now_dt.tzinfo)
            if exp <= now_dt:
                return _openai_error(401, "key_expired", "该 App Key 已过期")
        if (vk.ip_whitelist or "").strip():
            client_ip = _extract_client_ip(request)
            if not _is_ip_allowed(client_ip, vk.ip_whitelist):
                return _openai_error(403, "ip_not_allowed", f"来源 IP ({client_ip or 'unknown'}) 不在应用白名单内")
        raw_regs = (getattr(vk, "allowed_regions", "") or "").strip()
        if raw_regs:
            rset = {r.strip().lower() for r in raw_regs.replace(";", ",").split(",") if r.strip() and r.strip() != "*"}
            if rset:
                allowed_regions = rset

    result = await db.execute(
        select(ProviderModel)
        .join(Provider, ProviderModel.provider_id == Provider.id)
        .options(selectinload(ProviderModel.provider).selectinload(Provider.api_keys))
        .where(ProviderModel.enabled.is_(True), Provider.enabled.is_(True))
    )
    from app.core.async_protocols import parse_execution_config

    model_ids: set[str] = set()
    model_meta: dict[str, dict[str, Any]] = {}
    for pm in result.scalars().all():
        p = pm.provider
        if allowed_regions is not None:
            preg = (getattr(p, "region_tag", "") or "").strip().lower()
            if not preg or preg not in allowed_regions:
                continue
        if (
            not getattr(pm, "is_always_free", False)
            and pm.stop_on_free_exhausted
            and pm.free_quota_tokens > 0
            and pm.used_free_tokens >= pm.free_quota_tokens
        ):
            continue
        adapter = provider_registry.get(p.adapter_type)
        ready_keys = [k for k in p.api_keys if k.enabled and adapter.is_key_ready(p, k)]
        if adapter.preset.requires_api_key:
            if not ready_keys:
                continue
            if pm.bound_key_id and not pm.fallback_to_backup_keys:
                if not any(k.id == pm.bound_key_id for k in ready_keys):
                    continue
        model_ids.add(pm.model_name)
        exec_cfg = parse_execution_config(getattr(pm, "execution_config_json", "{}"))
        exec_mode = "async" if str(exec_cfg.get("execution_mode") or "sync").strip().lower() == "async" else "sync"
        out_mods = [s.strip().lower() for s in str(getattr(pm, "output_modalities", "") or "").split(",") if s.strip()]
        b_mode = str(getattr(pm, "billing_mode", "token") or "token").strip().lower()
        endpoints: dict[str, str] = {}
        if exec_mode == "async" or "video" in out_mods:
            endpoints["submit"] = "/v1/videos/generations"
            if exec_mode == "async":
                endpoints["poll"] = "/v1/videos/generations/{task_id}"
                endpoints["cancel"] = "/v1/videos/generations/{task_id}"
        elif b_mode == "realtime_ws":
            endpoints["realtime_ws"] = "/v1/realtime"
        elif b_mode == "per_image" or ("image" in out_mods and "text" not in out_mods):
            endpoints["images"] = "/v1/images/generations"
        elif b_mode == "per_10k_chars":
            endpoints["audio_speech"] = "/v1/audio/speech"
        elif b_mode == "per_minute":
            endpoints["audio_transcriptions"] = "/v1/audio/transcriptions"
        else:
            endpoints["chat"] = "/v1/chat/completions"

        existing_meta = model_meta.get(pm.model_name)
        if existing_meta is None:
            model_meta[pm.model_name] = {"execution_mode": exec_mode, "endpoints": endpoints}
        else:
            if exec_mode == "async":
                existing_meta["execution_mode"] = "async"
            existing_meta["endpoints"].update(endpoints)

    # Filter by app authorization grants
    if vk is not None:
        if (vk.model_access_mode or "all") == "restricted":
            granted = {g.model_name for g in (vk.model_grants or []) if g.enabled}
            model_ids = model_ids & granted
        else:
            legacy_raw = (vk.allowed_models or "*").strip()
            if legacy_raw and legacy_raw != "*":
                allowed_set = {m.strip() for m in legacy_raw.split(",") if m.strip()}
                enabled_grants = {g.model_name for g in (vk.model_grants or []) if g.enabled}
                if allowed_set or enabled_grants:
                    model_ids = model_ids & (allowed_set | enabled_grants)

    # Expose smart_router virtual model when enabled AND at least one target model is actually
    # available to this caller (keep restricted-app contract returning only explicitly granted models)
    scope_key = vk.key_value if vk is not None else None
    sr_resolved = next((r for r in plugin_manager.resolve_active(scope_key, phase="pre") if r.plugin.name == "smart_router"), None)
    if sr_resolved is not None:
        trig = str(sr_resolved.config.get("trigger_model") or "auto-route").strip()
        simple_m = str(sr_resolved.config.get("simple_model") or sr_resolved.config.get("fast_model") or "chat-fast").strip()
        complex_m = str(sr_resolved.config.get("complex_model") or sr_resolved.config.get("smart_model") or "chat-smart").strip()
        has_reachable_target = bool({simple_m, complex_m} & model_ids)
        if trig and has_reachable_target and (vk is None or (vk.model_access_mode or "all") != "restricted"):
            model_ids.add(trig)

    now = int(time.time())
    return {
        "object": "list",
        "data": [
            {
                "id": m,
                "object": "model",
                "created": now,
                "owned_by": "omnigate",
                "execution_mode": model_meta.get(m, {}).get("execution_mode", "sync"),
                "endpoints": model_meta.get(m, {}).get("endpoints", {"chat": "/v1/chat/completions"}),
            }
            for m in sorted(model_ids)
        ],
    }


def _dump_chat_message(m: Any) -> dict[str, Any]:
    """Dump ChatMessage while preserving `content` (null for tool_calls assistant turns, empty string otherwise)."""
    d = m.model_dump(exclude_none=True)
    if "content" not in d:
        d["content"] = None if d.get("tool_calls") else ""
    return d


def _normalize_cost_tags(raw: str | list[str] | None) -> str:
    if raw is None:
        return ""
    items = raw.split(",") if isinstance(raw, str) else list(raw)
    seen: list[str] = []
    for item in items:
        clean = str(item or "").strip()
        if clean and clean not in seen:
            seen.append(clean)
    return ",".join(seen)[:255]


def _extract_extra_params(req: ChatCompletionRequest | PlaygroundChatRequest) -> dict[str, Any]:
    raw = req.model_dump(exclude_none=True)
    reserved = {
        "api_key",
        "app_id",
        "model",
        "prompt",
        "messages",
        "stream",
        "temperature",
        "max_tokens",
        "simulate_429",
        "caller_user",
        "cost_tags",
        "caller_trace_id",
    }
    return {k: v for k, v in raw.items() if k not in reserved and not str(k).startswith("_")}


def _build_assistant_message(ctx: PluginContext, content: str) -> dict[str, Any]:
    msg: dict[str, Any] = {
        "role": "assistant",
        "content": None if (ctx.response_tool_calls and not content) else content,
    }
    if ctx.response_reasoning:
        msg["reasoning_content"] = ctx.response_reasoning
    if ctx.response_tool_calls:
        msg["tool_calls"] = ctx.response_tool_calls
    return msg


def _build_stream_delta_dict(delta: Any) -> dict[str, Any]:
    d: dict[str, Any] = {"role": "assistant"}
    if delta.content:
        d["content"] = delta.content
    if delta.reasoning_content:
        d["reasoning_content"] = delta.reasoning_content
    if delta.tool_calls:
        d["tool_calls"] = delta.tool_calls
    return d


@router.post("/v1/chat/completions")
async def chat_completions(
    req: ChatCompletionRequest,
    request: Request,
    authorization: str | None = Header(default=None),
    x_simulate_429: str | None = Header(default=None, alias="X-Simulate-429"),
    x_omnigate_user: str | None = Header(default=None, alias="X-OmniGate-User"),
    x_omnigate_trace_id: str | None = Header(default=None, alias="X-OmniGate-Trace-Id"),
    x_omnigate_tags: str | None = Header(default=None, alias="X-OmniGate-Tags"),
    x_omnigate_project: str | None = Header(default=None, alias="X-OmniGate-Project"),
    x_omnigate_allowed_regions: str | None = Header(default=None, alias="X-OmniGate-Allowed-Regions"),
    traceparent: str | None = Header(default=None, alias="traceparent"),
    db: AsyncSession = Depends(get_db),
):
    api_key = _extract_bearer(authorization)
    raw_tags = [t.strip() for t in (x_omnigate_tags or "").split(",") if t.strip()]
    if x_omnigate_project and x_omnigate_project.strip():
        proj_tag = f"project:{x_omnigate_project.strip()}"
        if proj_tag not in raw_tags:
            raw_tags.insert(0, proj_tag)
    allow_sim = settings.omnigate_debug or not settings.omnigate_admin_auth_enabled
    extra_params = _extract_extra_params(req)
    if x_omnigate_allowed_regions and x_omnigate_allowed_regions.strip():
        extra_params["_allowed_regions"] = x_omnigate_allowed_regions.strip()
    ctx = PluginContext(
        api_key=api_key,
        logical_model=req.model,
        messages=[_dump_chat_message(m) for m in req.messages],
        stream=req.stream,
        temperature=req.temperature,
        max_tokens=req.max_tokens,
        extra_params=extra_params,
        raw_request_body=req.model_dump(exclude_none=True),
        simulate_429=allow_sim and ((x_simulate_429 or "").lower() in {"1", "true", "yes"}),
        client_ip=_extract_client_ip(request),
        caller_user=(x_omnigate_user or "").strip(),
        caller_trace_id=(x_omnigate_trace_id or traceparent or "").strip(),
        cost_tags=",".join(raw_tags)[:255],
        db=db,
    )

    try:
        await plugin_manager.run_before_request(ctx)
    except PluginBlockError as exc:
        try:
            await plugin_manager.run_after_response(ctx)
        finally:
            auth_quota_plugin.release_for_ctx(ctx)
        retry_after = 60 if exc.status_code == 429 else (30 if exc.status_code == 503 else None)
        return _openai_error(
            exc.status_code,
            exc.error_code,
            exc.message,
            request_id=ctx.request_id,
            source="gateway",
            retry_after=retry_after,
        )
    except BaseException:
        auth_quota_plugin.release_for_ctx(ctx)
        raise

    created_ts = int(time.time())

    if req.stream:
        async def sse_generator() -> AsyncGenerator[str, None]:
            after_done = False
            released_via_task = False

            async def _finalize_once() -> None:
                nonlocal after_done
                if after_done:
                    return
                after_done = True
                await _run_stream_after_response(ctx)

            try:
                async for delta in execute_stream_with_fallback(ctx):
                    chunk_payload = {
                        "id": ctx.request_id,
                        "object": "chat.completion.chunk",
                        "created": created_ts,
                        "model": ctx.logical_model,
                        "choices": [
                            {
                                "index": 0,
                                "delta": _build_stream_delta_dict(delta),
                                "finish_reason": None,
                            }
                        ],
                    }
                    yield f"data: {json.dumps(chunk_payload, ensure_ascii=False)}\n\n"

                end_payload: dict[str, Any] = {
                    "id": ctx.request_id,
                    "object": "chat.completion.chunk",
                    "created": created_ts,
                    "model": ctx.logical_model,
                    "choices": [{"index": 0, "delta": {}, "finish_reason": ctx.finish_reason or "stop"}],
                }
                if not ctx.extra_params.get("_client_suppress_stream_usage"):
                    end_payload["usage"] = {
                        "prompt_tokens": ctx.prompt_tokens,
                        "completion_tokens": ctx.completion_tokens,
                        "total_tokens": ctx.prompt_tokens + ctx.completion_tokens,
                    }
                yield f"data: {json.dumps(end_payload, ensure_ascii=False)}\n\n"
                # Persist billing & audit BEFORE sending [DONE] so clients closing immediately
                # on [DONE] cannot cancel the DB commit.
                await _finalize_once()
                yield "data: [DONE]\n\n"
            except PluginBlockError as exc:
                ctx.status_code = exc.status_code
                await _finalize_once()
                err_payload = build_error_payload(
                    status_code=exc.status_code,
                    code=exc.error_code,
                    message=exc.message,
                    request_id=ctx.request_id,
                    source="gateway",
                )
                yield f"data: {json.dumps(err_payload, ensure_ascii=False)}\n\n"
                yield "data: [DONE]\n\n"
            except UpstreamError as exc:
                ctx.status_code = exc.status_code
                await _finalize_once()
                err_payload = build_error_payload(
                    status_code=exc.status_code,
                    code="upstream_error",
                    message=exc.message,
                    request_id=ctx.request_id,
                    source="upstream",
                    retry_after=10 if exc.status_code in {429, 502, 503, 504} else None,
                )
                yield f"data: {json.dumps(err_payload, ensure_ascii=False)}\n\n"
                yield "data: [DONE]\n\n"
            except (asyncio.CancelledError, GeneratorExit):
                if not after_done and ctx.status_code == 200:
                    ctx.status_code = 499
                    ctx.add_tag("client_disconnected")
                raise
            except Exception as exc:
                ctx.status_code = 500
                ctx.add_tag("internal_error")
                await _finalize_once()
                err_payload = build_error_payload(
                    status_code=500,
                    code="internal_stream_error",
                    message=str(exc) or "流式响应发生内部异常",
                    request_id=ctx.request_id,
                    source="gateway",
                )
                yield f"data: {json.dumps(err_payload, ensure_ascii=False)}\n\n"
                yield "data: [DONE]\n\n"
            finally:
                if not after_done:
                    after_done = True
                    released_via_task = True
                    task = asyncio.create_task(_run_stream_after_response(ctx, release_after=True))
                    _DETACHED_FINALIZE_TASKS.add(task)
                    task.add_done_callback(_DETACHED_FINALIZE_TASKS.discard)
                    try:
                        await asyncio.shield(task)
                    except asyncio.CancelledError:
                        pass
                if not released_via_task:
                    auth_quota_plugin.release_for_ctx(ctx)

        headers = {
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-OmniGate-Request-Id": ctx.request_id,
            "X-OmniGate-Cache": "HIT" if ctx.cache_hit else "MISS",
        }
        return StreamingResponse(sse_generator(), media_type="text/event-stream", headers=headers)

    try:
        try:
            content = await execute_non_stream_with_fallback(ctx)
        except PluginBlockError as exc:
            ctx.status_code = exc.status_code
            await plugin_manager.run_after_response(ctx)
            return _openai_error(
                exc.status_code,
                exc.error_code,
                exc.message,
                request_id=ctx.request_id,
                source="gateway",
            )
        except UpstreamError as exc:
            ctx.status_code = exc.status_code
            await plugin_manager.run_after_response(ctx)
            return _openai_error(
                exc.status_code,
                "upstream_error",
                exc.message,
                request_id=ctx.request_id,
                source="upstream",
                retry_after=10 if exc.status_code in {429, 502, 503, 504} else None,
            )

        try:
            await plugin_manager.run_after_response(ctx)
        except PluginBlockError as exc:
            retry_after = 60 if exc.status_code == 429 else (30 if exc.status_code == 503 else None)
            return _openai_error(
                exc.status_code,
                exc.error_code,
                exc.message,
                request_id=ctx.request_id,
                source="gateway",
                retry_after=retry_after,
            )
    finally:
        auth_quota_plugin.release_for_ctx(ctx)

    cand = ctx.selected_candidate
    provider_label = "response_cache" if ctx.cache_hit else (cand.provider.name if cand else "unknown")
    key_label = "" if ctx.cache_hit or not cand else cand.key_label

    final_content = ctx.response_text if ctx.output_guard_hit else content
    resp_body = {
        "id": ctx.request_id,
        "object": "chat.completion",
        "created": created_ts,
        "model": ctx.logical_model,
        "choices": [
            {
                "index": 0,
                "message": _build_assistant_message(ctx, final_content),
                "finish_reason": ctx.finish_reason or "stop",
            }
        ],
        "usage": {
            "prompt_tokens": ctx.prompt_tokens,
            "completion_tokens": ctx.completion_tokens,
            "total_tokens": ctx.prompt_tokens + ctx.completion_tokens,
        },
    }
    return JSONResponse(
        content=resp_body,
        headers={
            "X-OmniGate-Request-Id": ctx.request_id,
            "X-OmniGate-Provider": _safe_header_val(provider_label),
            "X-OmniGate-Provider-Key": _safe_header_val(key_label),
            "X-OmniGate-Cache": "HIT" if ctx.cache_hit else "MISS",
            "X-OmniGate-Fallback": "true" if ctx.fallback_triggered else "false",
        },
    )


async def _build_playground_ctx(
    req: PlaygroundChatRequest,
    db: AsyncSession,
    *,
    stream: bool,
    principal: AuthPrincipal | None = None,
    request: Request | None = None,
) -> PluginContext:
    from fastapi import HTTPException
    from app.db.models import VirtualKey

    resolved_api_key = (req.api_key or "").strip()
    internal_trusted = False
    vk_by_id: VirtualKey | None = None
    if req.app_id is not None:
        vk_by_id = await db.get(VirtualKey, req.app_id)
        if vk_by_id is not None:
            if principal is not None and not principal.can_access_app(vk_by_id):
                raise HTTPException(status_code=403, detail="权限不足：当前角色数据范围不允许使用该应用发起调试")
            if not resolved_api_key:
                resolved_api_key = vk_by_id.key_value
                internal_trusted = True

    if resolved_api_key and not internal_trusted:
        key_h = hash_app_key(resolved_api_key)
        vk_by_key = (
            await db.execute(
                select(VirtualKey).where(
                    or_(
                        VirtualKey.key_hash == key_h,
                        VirtualKey.secondary_key_hash == key_h,
                        VirtualKey.key_value == resolved_api_key,
                    )
                )
            )
        ).scalar_one_or_none()
        if vk_by_id is not None and vk_by_key is not None and vk_by_key.id != vk_by_id.id:
            raise HTTPException(status_code=403, detail="app_id 与 api_key 归属不一致，拒绝跨应用调试")
        if (
            vk_by_key is not None
            and principal is not None
            and not principal.is_super_admin
            and principal.data_scope != "all"
            and not principal.can_access_app(vk_by_key)
        ):
            raise HTTPException(status_code=403, detail="权限不足：当前角色数据范围不允许使用该 App Key 发起调试")

    allow_sim = (
        settings.omnigate_debug
        or not settings.omnigate_admin_auth_enabled
        or bool(principal and principal.is_super_admin)
    )
    messages = (
        [_dump_chat_message(m) for m in req.messages]
        if req.messages
        else [{"role": "user", "content": req.prompt}]
    )
    return PluginContext(
        api_key=resolved_api_key,
        logical_model=req.model,
        messages=messages,
        stream=stream,
        temperature=req.temperature,
        max_tokens=req.max_tokens,
        extra_params=_extract_extra_params(req),
        simulate_429=bool(req.simulate_429) and allow_sim,
        client_ip=_extract_client_ip(request) if request is not None else "",
        caller_user=(req.caller_user or "").strip()[:120],
        caller_trace_id=(req.caller_trace_id or "").strip()[:120],
        cost_tags=_normalize_cost_tags(req.cost_tags),
        internal_trusted=internal_trusted,
        db=db,
    )


def _extract_pii_diff(ctx: PluginContext) -> dict[str, Any] | None:
    if not ctx.pii_hit:
        return None
    orig_user = next(
        (m.get("content", "") for m in reversed(ctx.original_messages) if m.get("role") == "user"),
        ctx.original_messages[0].get("content", "") if ctx.original_messages else "",
    )
    masked_user = next(
        (m.get("content", "") for m in reversed(ctx.messages) if m.get("role") == "user"),
        ctx.messages[0].get("content", "") if ctx.messages else "",
    )
    return {"original": orig_user, "masked": masked_user, "replacements": ctx.pii_map}


def _playground_response_headers(ctx: PluginContext, content_type: str = "application/json") -> dict[str, str]:
    cand = ctx.selected_candidate
    provider_label = "response_cache" if ctx.cache_hit else (cand.provider.name if cand else "gateway")
    key_label = "" if ctx.cache_hit or not cand else cand.key_label
    headers = {
        "Content-Type": content_type,
        "X-OmniGate-Request-Id": ctx.request_id,
        "X-OmniGate-Provider": provider_label,
        "X-OmniGate-Cache": "HIT" if ctx.cache_hit else "MISS",
        "X-OmniGate-Fallback": "true" if ctx.fallback_triggered else "false",
    }
    if key_label:
        headers["X-OmniGate-Provider-Key"] = key_label
    if ctx.status_code == 429:
        headers["Retry-After"] = "60"
    elif ctx.status_code == 503:
        headers["Retry-After"] = "30"
    return headers


@router.post("/api/playground/chat")
async def playground_chat(
    req: PlaygroundChatRequest,
    request: Request,
    principal: AuthPrincipal = Depends(require_perm("tester:use")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    ctx = await _build_playground_ctx(req, db, stream=False, principal=principal, request=request)
    created_ts = int(time.time())

    try:
        try:
            await plugin_manager.run_before_request(ctx)
            content = await execute_non_stream_with_fallback(ctx)
        except PluginBlockError as exc:
            ctx.status_code = exc.status_code
            await plugin_manager.run_after_response(ctx)
            retry_after = 60 if exc.status_code == 429 else (30 if exc.status_code == 503 else None)
            raw_err = build_error_payload(
                status_code=exc.status_code,
                code=exc.error_code,
                message=exc.message,
                request_id=ctx.request_id,
                source="gateway",
                retry_after=retry_after,
            )
            return {
                "ok": False,
                "request_id": ctx.request_id,
                "status_code": exc.status_code,
                "error_code": exc.error_code,
                "error_message": exc.message,
                "provider_name": exc.plugin_name,
                "provider_key_label": "",
                "tags": ctx.tags,
                "ttft_ms": ctx.ttft_ms,
                "total_ms": ctx.total_ms,
                "prompt_tokens": 0,
                "completion_tokens": 0,
                "cost_cny": 0.0,
                "pii_diff": None,
                "plugin_trace": [t.to_dict() for t in ctx.plugin_trace],
                "raw_response": raw_err,
                "response_headers": _playground_response_headers(ctx),
            }
        except UpstreamError as exc:
            ctx.status_code = exc.status_code
            await plugin_manager.run_after_response(ctx)
            raw_err = build_error_payload(
                status_code=exc.status_code,
                code="upstream_error",
                message=exc.message,
                request_id=ctx.request_id,
                source="upstream",
                retry_after=10 if exc.status_code in {429, 502, 503, 504} else None,
            )
            return {
                "ok": False,
                "request_id": ctx.request_id,
                "status_code": exc.status_code,
                "error_code": "upstream_error",
                "error_message": exc.message,
                "provider_name": exc.provider_name,
                "provider_key_label": "",
                "tags": ctx.tags,
                "ttft_ms": ctx.ttft_ms,
                "total_ms": ctx.total_ms,
                "prompt_tokens": 0,
                "completion_tokens": 0,
                "cost_cny": 0.0,
                "pii_diff": None,
                "plugin_trace": [t.to_dict() for t in ctx.plugin_trace],
                "raw_response": raw_err,
                "response_headers": _playground_response_headers(ctx),
            }

        try:
            await plugin_manager.run_after_response(ctx)
        except PluginBlockError as exc:
            retry_after = 60 if exc.status_code == 429 else (30 if exc.status_code == 503 else None)
            raw_err = build_error_payload(
                status_code=exc.status_code,
                code=exc.error_code,
                message=exc.message,
                request_id=ctx.request_id,
                source="gateway",
                retry_after=retry_after,
            )
            return {
                "ok": False,
                "request_id": ctx.request_id,
                "status_code": exc.status_code,
                "error_code": exc.error_code,
                "error_message": exc.message,
                "provider_name": exc.plugin_name,
                "provider_key_label": "",
                "tags": ctx.tags,
                "ttft_ms": ctx.ttft_ms,
                "total_ms": ctx.total_ms,
                "prompt_tokens": ctx.prompt_tokens,
                "completion_tokens": ctx.completion_tokens,
                "cost_cny": ctx.cost_cny,
                "pii_diff": _extract_pii_diff(ctx),
                "plugin_trace": [t.to_dict() for t in ctx.plugin_trace],
                "raw_response": raw_err,
                "response_headers": _playground_response_headers(ctx),
            }
    finally:
        auth_quota_plugin.release_for_ctx(ctx)

    final_content = ctx.response_text if ctx.output_guard_hit else content
    cand = ctx.selected_candidate
    provider_label = "response_cache 命中" if ctx.cache_hit else (cand.provider.name if cand else "unknown")
    key_label = "" if ctx.cache_hit or not cand else cand.key_label

    raw_openai_resp = {
        "id": ctx.request_id,
        "object": "chat.completion",
        "created": created_ts,
        "model": ctx.logical_model,
        "choices": [
            {
                "index": 0,
                "message": _build_assistant_message(ctx, final_content),
                "finish_reason": ctx.finish_reason or "stop",
            }
        ],
        "usage": {
            "prompt_tokens": ctx.prompt_tokens,
            "completion_tokens": ctx.completion_tokens,
            "total_tokens": ctx.prompt_tokens + ctx.completion_tokens,
        },
    }

    return {
        "ok": True,
        "request_id": ctx.request_id,
        "status_code": 200,
        "content": final_content,
        "reasoning_content": ctx.response_reasoning,
        "tool_calls": ctx.response_tool_calls,
        "provider_name": provider_label,
        "provider_key_label": key_label,
        "cache_hit": ctx.cache_hit,
        "fallback_triggered": ctx.fallback_triggered,
        "tags": ctx.tags,
        "ttft_ms": ctx.ttft_ms,
        "total_ms": ctx.total_ms,
        "prompt_tokens": ctx.prompt_tokens,
        "completion_tokens": ctx.completion_tokens,
        "cost_cny": ctx.cost_cny,
        "pii_diff": _extract_pii_diff(ctx),
        "plugin_trace": [t.to_dict() for t in ctx.plugin_trace],
        "raw_response": raw_openai_resp,
        "response_headers": _playground_response_headers(ctx),
    }


@router.post("/api/playground/stream")
async def playground_stream(
    req: PlaygroundChatRequest,
    request: Request,
    principal: AuthPrincipal = Depends(require_perm("tester:use")),
    db: AsyncSession = Depends(get_db),
):
    ctx = await _build_playground_ctx(req, db, stream=True, principal=principal, request=request)
    created_ts = int(time.time())

    async def sse_gen() -> AsyncGenerator[str, None]:
        after_done = False
        released_via_task = False

        async def _finalize_once() -> None:
            nonlocal after_done
            if after_done:
                return
            after_done = True
            await _run_stream_after_response(ctx)

        try:
            try:
                async with AsyncSessionLocal() as pre_db:
                    ctx.db = pre_db
                    await plugin_manager.run_before_request(ctx)
            except PluginBlockError as exc:
                ctx.status_code = exc.status_code
                await _finalize_once()
                retry_after = 60 if exc.status_code == 429 else (30 if exc.status_code == 503 else None)
                raw_err = build_error_payload(
                    status_code=exc.status_code,
                    code=exc.error_code,
                    message=exc.message,
                    request_id=ctx.request_id,
                    source="gateway",
                    retry_after=retry_after,
                )
                yield f"data: {json.dumps(raw_err, ensure_ascii=False)}\n\n"
                meta = {
                    "ok": False,
                    "request_id": ctx.request_id,
                    "status_code": exc.status_code,
                    "error_code": exc.error_code,
                    "error_message": exc.message,
                    "provider_name": exc.plugin_name,
                    "provider_key_label": "",
                    "tags": ctx.tags,
                    "ttft_ms": ctx.ttft_ms,
                    "total_ms": ctx.total_ms,
                    "prompt_tokens": 0,
                    "completion_tokens": 0,
                    "cost_cny": 0.0,
                    "pii_diff": None,
                    "plugin_trace": [t.to_dict() for t in ctx.plugin_trace],
                    "raw_response": raw_err,
                    "response_headers": _playground_response_headers(ctx, "text/event-stream"),
                }
                yield f"event: omnigate_meta\ndata: {json.dumps(meta, ensure_ascii=False)}\n\n"
                yield "data: [DONE]\n\n"
                return

            err_state: dict[str, Any] | None = None
            try:
                async for delta in execute_stream_with_fallback(ctx):
                    chunk_payload = {
                        "id": ctx.request_id,
                        "object": "chat.completion.chunk",
                        "created": created_ts,
                        "model": ctx.logical_model,
                        "choices": [
                            {
                                "index": 0,
                                "delta": _build_stream_delta_dict(delta),
                                "finish_reason": None,
                            }
                        ],
                    }
                    yield f"data: {json.dumps(chunk_payload, ensure_ascii=False)}\n\n"

                end_payload = {
                    "id": ctx.request_id,
                    "object": "chat.completion.chunk",
                    "created": created_ts,
                    "model": ctx.logical_model,
                    "choices": [{"index": 0, "delta": {}, "finish_reason": ctx.finish_reason or "stop"}],
                }
                yield f"data: {json.dumps(end_payload, ensure_ascii=False)}\n\n"
            except PluginBlockError as exc:
                ctx.status_code = exc.status_code
                err_state = {
                    "status_code": exc.status_code,
                    "code": exc.error_code,
                    "message": exc.message,
                    "provider_name": "gateway",
                }
                raw_err = build_error_payload(
                    status_code=exc.status_code,
                    code=exc.error_code,
                    message=exc.message,
                    request_id=ctx.request_id,
                    source="gateway",
                )
                yield f"data: {json.dumps(raw_err, ensure_ascii=False)}\n\n"
            except UpstreamError as exc:
                ctx.status_code = exc.status_code
                err_state = {
                    "status_code": exc.status_code,
                    "code": "upstream_error",
                    "message": exc.message,
                    "provider_name": exc.provider_name,
                }
                raw_err = build_error_payload(
                    status_code=exc.status_code,
                    code="upstream_error",
                    message=exc.message,
                    request_id=ctx.request_id,
                    source="upstream",
                    retry_after=10 if exc.status_code in {429, 502, 503, 504} else None,
                )
                yield f"data: {json.dumps(raw_err, ensure_ascii=False)}\n\n"
            except Exception as exc:
                ctx.status_code = 500
                ctx.add_tag("internal_error")
                err_state = {
                    "status_code": 500,
                    "code": "internal_stream_error",
                    "message": str(exc) or "流式响应发生内部异常",
                    "provider_name": "gateway",
                }
                raw_err = build_error_payload(
                    status_code=500,
                    code="internal_stream_error",
                    message=err_state["message"],
                    request_id=ctx.request_id,
                    source="gateway",
                )
                yield f"data: {json.dumps(raw_err, ensure_ascii=False)}\n\n"

            await _finalize_once()

            cand = ctx.selected_candidate
            provider_label = "response_cache 命中" if ctx.cache_hit else (cand.provider.name if cand else "unknown")
            key_label = "" if ctx.cache_hit or not cand else cand.key_label

            meta = {
                "ok": err_state is None,
                "request_id": ctx.request_id,
                "status_code": err_state["status_code"] if err_state else 200,
                "error_code": err_state["code"] if err_state else None,
                "error_message": err_state["message"] if err_state else None,
                "provider_name": err_state["provider_name"] if err_state else provider_label,
                "provider_key_label": "" if err_state else key_label,
                "cache_hit": ctx.cache_hit,
                "fallback_triggered": ctx.fallback_triggered,
                "tags": ctx.tags,
                "ttft_ms": ctx.ttft_ms,
                "total_ms": ctx.total_ms,
                "prompt_tokens": ctx.prompt_tokens,
                "completion_tokens": ctx.completion_tokens,
                "cost_cny": ctx.cost_cny,
                "pii_diff": _extract_pii_diff(ctx),
                "plugin_trace": [t.to_dict() for t in ctx.plugin_trace],
                "response_headers": _playground_response_headers(ctx, "text/event-stream"),
            }
            yield f"event: omnigate_meta\ndata: {json.dumps(meta, ensure_ascii=False)}\n\n"
            yield "data: [DONE]\n\n"
        except (asyncio.CancelledError, GeneratorExit):
            if not after_done and ctx.status_code == 200:
                ctx.status_code = 499
                ctx.add_tag("client_disconnected")
            raise
        finally:
            if not after_done:
                after_done = True
                released_via_task = True
                task = asyncio.create_task(_run_stream_after_response(ctx, release_after=True))
                _DETACHED_FINALIZE_TASKS.add(task)
                task.add_done_callback(_DETACHED_FINALIZE_TASKS.discard)
                try:
                    await asyncio.shield(task)
                except asyncio.CancelledError:
                    pass
            if not released_via_task:
                auth_quota_plugin.release_for_ctx(ctx)

    return StreamingResponse(
        sse_gen(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-OmniGate-Request-Id": ctx.request_id,
        },
    )
