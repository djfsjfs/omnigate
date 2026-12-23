from __future__ import annotations

import json
import time
from collections.abc import AsyncGenerator
from typing import Any
from urllib.parse import quote

from fastapi import APIRouter, Depends, Header, Request
from fastapi.responses import JSONResponse, StreamingResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.errors import build_error_payload, build_openai_error_response
from app.core.plugin_engine import PluginBlockError, PluginContext, plugin_manager
from app.core.security import AuthPrincipal, require_perm
from app.core.providers import provider_registry
from app.core.upstream import (
    UpstreamError,
    execute_non_stream_with_fallback,
    execute_stream_with_fallback,
)
from app.db.database import get_db
from app.db.models import Provider, ProviderModel
from app.plugins import auth_quota_plugin
from app.schemas.api_schemas import ChatCompletionRequest, PlaygroundChatRequest

router = APIRouter()


def _extract_client_ip(request: Request) -> str:
    xff = request.headers.get("x-forwarded-for") or ""
    if xff:
        return xff.split(",")[0].strip()
    return request.client.host if request.client else ""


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
    authorization: str | None = Header(default=None),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    result = await db.execute(
        select(ProviderModel)
        .join(Provider, ProviderModel.provider_id == Provider.id)
        .options(selectinload(ProviderModel.provider).selectinload(Provider.api_keys))
        .where(ProviderModel.enabled.is_(True), Provider.enabled.is_(True))
    )
    model_ids: set[str] = set()
    for pm in result.scalars().all():
        p = pm.provider
        adapter = provider_registry.get(p.adapter_type)
        ready_keys = [k for k in p.api_keys if k.enabled and adapter.is_key_ready(p, k)]
        if adapter.preset.requires_api_key and not ready_keys:
            continue
        model_ids.add(pm.model_name)

    # Expose smart_router virtual model (default 'auto-route') when enabled
    sr_resolved = next((r for r in plugin_manager.resolve_active(None, phase="pre") if r.plugin.name == "smart_router"), None)
    if sr_resolved is not None:
        trig = str(sr_resolved.config.get("trigger_model") or "auto-route").strip()
        if trig:
            model_ids.add(trig)

    # If caller supplies a Bearer App Key, filter returned models by that app's authorization grants
    api_key = _extract_bearer(authorization)
    if api_key:
        from app.db.models import VirtualKey

        vk_res = await db.execute(
            select(VirtualKey)
            .options(selectinload(VirtualKey.model_grants))
            .where(VirtualKey.key_value == api_key)
        )
        vk = vk_res.scalar_one_or_none()
        if vk is not None:
            if not vk.active:
                model_ids = set()
            elif (vk.model_access_mode or "all") == "restricted":
                granted = {g.model_name for g in (vk.model_grants or []) if g.enabled}
                model_ids = model_ids & granted

    now = int(time.time())
    return {
        "object": "list",
        "data": [
            {"id": m, "object": "model", "created": now, "owned_by": "omnigate"}
            for m in sorted(model_ids)
        ],
    }


def _extract_extra_params(req: ChatCompletionRequest | PlaygroundChatRequest) -> dict[str, Any]:
    raw = req.model_dump(exclude_none=True)
    reserved = {"api_key", "app_id", "model", "prompt", "messages", "stream", "temperature", "max_tokens", "simulate_429"}
    return {k: v for k, v in raw.items() if k not in reserved}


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
    db: AsyncSession = Depends(get_db),
):
    api_key = _extract_bearer(authorization)
    ctx = PluginContext(
        api_key=api_key,
        logical_model=req.model,
        messages=[m.model_dump(exclude_none=True) for m in req.messages],
        stream=req.stream,
        temperature=req.temperature,
        max_tokens=req.max_tokens,
        extra_params=_extract_extra_params(req),
        simulate_429=(x_simulate_429 or "").lower() in {"1", "true", "yes"},
        client_ip=_extract_client_ip(request),
        caller_user=(x_omnigate_user or "").strip(),
        caller_trace_id=(x_omnigate_trace_id or "").strip(),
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

    created_ts = int(time.time())

    if req.stream:
        async def sse_generator() -> AsyncGenerator[str, None]:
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
                    "usage": {
                        "prompt_tokens": ctx.prompt_tokens,
                        "completion_tokens": ctx.completion_tokens,
                        "total_tokens": ctx.prompt_tokens + ctx.completion_tokens,
                    },
                }
                yield f"data: {json.dumps(end_payload, ensure_ascii=False)}\n\n"
                yield "data: [DONE]\n\n"
            except UpstreamError as exc:
                ctx.status_code = exc.status_code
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
            finally:
                try:
                    await plugin_manager.run_after_response(ctx)
                finally:
                    auth_quota_plugin.release_for_ctx(ctx)

        headers = {
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-OmniGate-Request-Id": ctx.request_id,
            "X-OmniGate-Cache": "HIT" if ctx.cache_hit else "MISS",
        }
        return StreamingResponse(sse_generator(), media_type="text/event-stream", headers=headers)

    try:
        content = await execute_non_stream_with_fallback(ctx)
    except UpstreamError as exc:
        ctx.status_code = exc.status_code
        try:
            await plugin_manager.run_after_response(ctx)
        finally:
            auth_quota_plugin.release_for_ctx(ctx)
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
    finally:
        auth_quota_plugin.release_for_ctx(ctx)

    cand = ctx.selected_candidate
    provider_label = "response_cache" if ctx.cache_hit else (cand.provider.name if cand else "unknown")
    key_label = "" if ctx.cache_hit or not cand else cand.key_label

    resp_body = {
        "id": ctx.request_id,
        "object": "chat.completion",
        "created": created_ts,
        "model": ctx.logical_model,
        "choices": [
            {
                "index": 0,
                "message": _build_assistant_message(ctx, content),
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
) -> PluginContext:
    resolved_api_key = req.api_key
    if req.app_id is not None and not resolved_api_key:
        from fastapi import HTTPException
        from app.db.models import VirtualKey

        vk = await db.get(VirtualKey, req.app_id)
        if vk is not None:
            if principal is not None and not principal.can_access_app(vk):
                raise HTTPException(status_code=403, detail="权限不足：当前角色数据范围不允许使用该应用发起调试")
            resolved_api_key = vk.key_value

    messages = (
        [m.model_dump(exclude_none=True) for m in req.messages]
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
        simulate_429=req.simulate_429,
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
    principal: AuthPrincipal = Depends(require_perm("tester:use")),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    ctx = await _build_playground_ctx(req, db, stream=False, principal=principal)
    created_ts = int(time.time())

    try:
        await plugin_manager.run_before_request(ctx)
        content = await execute_non_stream_with_fallback(ctx)
    except PluginBlockError as exc:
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

    await plugin_manager.run_after_response(ctx)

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
                "message": _build_assistant_message(ctx, content),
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
        "content": content,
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
    principal: AuthPrincipal = Depends(require_perm("tester:use")),
    db: AsyncSession = Depends(get_db),
):
    ctx = await _build_playground_ctx(req, db, stream=True, principal=principal)
    created_ts = int(time.time())

    async def sse_gen() -> AsyncGenerator[str, None]:
        try:
            await plugin_manager.run_before_request(ctx)
        except PluginBlockError as exc:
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
        finally:
            await plugin_manager.run_after_response(ctx)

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

    return StreamingResponse(
        sse_gen(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-OmniGate-Request-Id": ctx.request_id,
        },
    )
