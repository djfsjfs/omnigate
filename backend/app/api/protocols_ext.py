from __future__ import annotations

import asyncio
import base64
import json
import struct
import time
import uuid
from collections.abc import AsyncGenerator
from typing import Any

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse
import httpx
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.adaptive_router import adaptive_router
from app.core.async_protocols import parse_execution_config
from app.core.billing_rules import estimate_audio_duration_sec
from app.core.circuit_breaker import circuit_breakers
from app.core.errors import build_openai_error_response
from app.core.fast_json import fast_dumps
from app.core.http_client import get_http_client
from app.core.kernel import gateway_kernel
from app.core.plugin_engine import PluginBlockError, PluginContext, plugin_manager
from app.core.protocol_translators import gemini_to_openai_request, openai_result_to_gemini_response
from app.core.providers import breaker_key_for_api_key, provider_registry
from app.core.security import extract_client_ip, hash_app_key, validate_upstream_base_url_async
from app.core.task_service import cancel_gateway_task, poll_gateway_task, submit_async_video_task
from app.core.upstream import (
    UpstreamError,
    execute_non_stream_with_fallback,
    execute_stream_with_fallback,
)
from app.db.database import AsyncSessionLocal, get_db
from app.db.models import VirtualKey
from app.plugins import auth_quota_plugin
from app.plugins.auth_quota import _is_ip_allowed

ext_protocols_router = APIRouter(tags=["protocols-ext"])

# Minimal 1x1 transparent PNG (67 bytes) for zero-dependency Mock image demo
_MOCK_PNG_B64 = (
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNkYAAAAAYAAjCB0C8AAAAASUVORK5CYII="
)


def _minimal_silent_wav_bytes() -> bytes:
    """Generate a valid minimal 0.1s 8kHz 8-bit mono silent WAV buffer for Mock TTS demos."""
    sample_rate = 8000
    num_samples = 800
    data = bytes([128] * num_samples)
    header = struct.pack(
        "<4sI4s4sIHHIIHH4sI",
        b"RIFF",
        36 + len(data),
        b"WAVE",
        b"fmt ",
        16,
        1,
        1,
        sample_rate,
        sample_rate,
        1,
        8,
        b"data",
        len(data),
    )
    return header + data


def _extract_bearer_or_header(authorization: str | None, *alt_keys: str | None) -> str:
    for k in alt_keys:
        if k and k.strip():
            return k.strip()
    if authorization:
        parts = authorization.strip().split(" ", 1)
        if len(parts) == 2 and parts[0].lower() == "bearer":
            return parts[1].strip()
        return authorization.strip()
    return ""


_DETACHED_EXT_FINALIZE_TASKS = gateway_kernel._detached_tasks


def _schedule_detached_ext_finalize(ctx: PluginContext) -> asyncio.Task[Any]:
    return gateway_kernel.track_task(gateway_kernel.run_after_response_isolated(ctx, release_after=True))


# ==================== 1. OPENAI RESPONSES API (/v1/responses) ====================


class OpenAIResponsesRequest(BaseModel):
    model_config = ConfigDict(extra="allow")

    model: str
    input: str | list[dict[str, Any]]
    instructions: str | None = None
    temperature: float | None = Field(default=None, ge=0.0, le=2.0, allow_inf_nan=False)
    max_output_tokens: int | None = Field(default=None, ge=1, le=2_000_000)
    stream: bool = False
    tools: list[dict[str, Any]] | None = None


def _translate_responses_input(req: OpenAIResponsesRequest) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    messages: list[dict[str, Any]] = []
    if req.instructions and req.instructions.strip():
        messages.append({"role": "system", "content": req.instructions.strip()})
    if isinstance(req.input, str):
        messages.append({"role": "user", "content": req.input})
    elif isinstance(req.input, list):
        for item in req.input:
            if not isinstance(item, dict):
                continue
            item_type = str(item.get("type") or "").strip()
            # B-09: Preserve Responses API multi-turn function_call & function_call_output history
            if item_type == "function_call":
                call_id = str(item.get("call_id") or item.get("id") or f"call_{uuid.uuid4().hex[:10]}")
                fn_name = str(item.get("name") or "")
                raw_args = item.get("arguments")
                args_str = raw_args if isinstance(raw_args, str) else fast_dumps(raw_args or {})
                tc_obj = {
                    "id": call_id,
                    "type": "function",
                    "function": {"name": fn_name, "arguments": args_str},
                }
                if messages and messages[-1].get("role") == "assistant" and isinstance(messages[-1].get("tool_calls"), list):
                    messages[-1]["tool_calls"].append(tc_obj)
                else:
                    messages.append({"role": "assistant", "content": None, "tool_calls": [tc_obj]})
                continue
            if item_type == "function_call_output":
                call_id = str(item.get("call_id") or item.get("id") or "")
                raw_out = item.get("output")
                out_str = raw_out if isinstance(raw_out, str) else fast_dumps(raw_out if raw_out is not None else "")
                messages.append({"role": "tool", "tool_call_id": call_id, "content": out_str})
                continue

            role = str(item.get("role") or "user")
            content = item.get("content")
            if isinstance(content, str):
                messages.append({"role": role, "content": content})
            elif isinstance(content, list):
                oai_parts: list[dict[str, Any]] = []
                for p in content:
                    if not isinstance(p, dict):
                        continue
                    ptype = p.get("type")
                    if ptype in {"input_text", "text", "output_text"} and p.get("text") is not None:
                        oai_parts.append({"type": "text", "text": str(p["text"])})
                    elif ptype == "input_image" and p.get("image_url"):
                        raw_img = p["image_url"]
                        img_url = raw_img.get("url") if isinstance(raw_img, dict) else raw_img
                        if img_url:
                            img_payload: dict[str, Any] = {"url": str(img_url)}
                            if isinstance(raw_img, dict) and raw_img.get("detail"):
                                img_payload["detail"] = str(raw_img["detail"])
                            elif p.get("detail"):
                                img_payload["detail"] = str(p["detail"])
                            oai_parts.append({"type": "image_url", "image_url": img_payload})
                if oai_parts:
                    messages.append({"role": role, "content": oai_parts})
    extra: dict[str, Any] = {}
    if req.tools:
        oai_tools = []
        for t in req.tools:
            if not isinstance(t, dict):
                continue
            if t.get("type") == "function" and t.get("function"):
                oai_tools.append(t)
            elif t.get("type") == "function" and t.get("name"):
                oai_tools.append(
                    {
                        "type": "function",
                        "function": {
                            "name": t["name"],
                            "description": t.get("description") or "",
                            "parameters": t.get("parameters") or {"type": "object", "properties": {}},
                        },
                    }
                )
        if oai_tools:
            extra["tools"] = oai_tools
    return messages or [{"role": "user", "content": ""}], extra


@ext_protocols_router.post("/v1/responses")
async def openai_responses_endpoint(
    body: OpenAIResponsesRequest,
    request: Request,
    authorization: str | None = Header(default=None),
    x_omnigate_user: str | None = Header(default=None, alias="X-OmniGate-User"),
    x_omnigate_trace_id: str | None = Header(default=None, alias="X-OmniGate-Trace-Id"),
    x_omnigate_tags: str | None = Header(default=None, alias="X-OmniGate-Tags"),
    db: AsyncSession = Depends(get_db),
):
    app_key = _extract_bearer_or_header(authorization)
    messages, extra = _translate_responses_input(body)
    ctx = PluginContext(
        api_key=app_key,
        logical_model=body.model,
        messages=messages,
        stream=body.stream,
        temperature=body.temperature,
        max_tokens=body.max_output_tokens,
        extra_params=extra,
        client_ip=extract_client_ip(request),
        caller_user=(x_omnigate_user or "").strip()[:120],
        caller_trace_id=(x_omnigate_trace_id or "").strip()[:120],
        cost_tags=(x_omnigate_tags or "").strip()[:255],
        db=db,
    )
    ctx.add_tag("responses_api")

    try:
        await plugin_manager.run_before_request(ctx)
    except PluginBlockError as exc:
        ctx.status_code = exc.status_code
        try:
            await plugin_manager.run_on_error(ctx, exc)
            await plugin_manager.run_after_response(ctx)
        finally:
            auth_quota_plugin.release_for_ctx(ctx)
        return build_openai_error_response(
            status_code=exc.status_code,
            code=exc.error_code,
            message=exc.message,
            request_id=ctx.request_id,
            source="plugin",
            plugin=exc.plugin_name,
        )
    except BaseException:
        auth_quota_plugin.release_for_ctx(ctx)
        raise

    resp_id = f"resp_{uuid.uuid4().hex[:16]}"
    msg_id = f"msg_{uuid.uuid4().hex[:12]}"
    created_ts = int(time.time())

    if body.stream:

        async def _sse_gen() -> AsyncGenerator[str, None]:
            finalized = False
            try:
                created_evt = {
                    "type": "response.created",
                    "response": {"id": resp_id, "object": "response", "created_at": created_ts, "status": "in_progress", "model": body.model},
                }
                yield f"event: response.created\ndata: {fast_dumps(created_evt)}\n\n"
                # B-09: Track & emit streaming function_call items alongside text deltas
                stream_tool_calls: dict[int, dict[str, str]] = {}
                emitted_tc_added: set[int] = set()
                async for delta in execute_stream_with_fallback(ctx):
                    if delta.content:
                        ev = {"type": "response.output_text.delta", "item_id": msg_id, "delta": delta.content}
                        yield f"event: response.output_text.delta\ndata: {fast_dumps(ev)}\n\n"
                    if delta.tool_calls:
                        for pos, tc_delta in enumerate(delta.tool_calls):
                            if not isinstance(tc_delta, dict):
                                continue
                            idx = int(tc_delta.get("index", pos) or 0)
                            entry = stream_tool_calls.setdefault(
                                idx,
                                {
                                    "id": f"fc_{uuid.uuid4().hex[:10]}",
                                    "call_id": f"call_{uuid.uuid4().hex[:10]}",
                                    "name": "",
                                    "arguments": "",
                                },
                            )
                            if tc_delta.get("id"):
                                entry["id"] = str(tc_delta["id"])
                                entry["call_id"] = str(tc_delta["id"])
                            fn_d = tc_delta.get("function") if isinstance(tc_delta.get("function"), dict) else {}
                            if fn_d.get("name"):
                                entry["name"] = str(fn_d["name"])
                            if idx not in emitted_tc_added and (entry["name"] or tc_delta.get("id")):
                                emitted_tc_added.add(idx)
                                added_evt = {
                                    "type": "response.output_item.added",
                                    "output_index": idx + 1,
                                    "item": {
                                        "id": entry["id"],
                                        "type": "function_call",
                                        "status": "in_progress",
                                        "call_id": entry["call_id"],
                                        "name": entry["name"],
                                        "arguments": "",
                                    },
                                }
                                yield f"event: response.output_item.added\ndata: {fast_dumps(added_evt)}\n\n"
                            arg_chunk = fn_d.get("arguments")
                            if isinstance(arg_chunk, str) and arg_chunk:
                                entry["arguments"] += arg_chunk
                                arg_evt = {
                                    "type": "response.function_call_arguments.delta",
                                    "item_id": entry["id"],
                                    "output_index": idx + 1,
                                    "delta": arg_chunk,
                                }
                                yield f"event: response.function_call_arguments.delta\ndata: {fast_dumps(arg_evt)}\n\n"

                done_evt = {"type": "response.output_text.done", "item_id": msg_id, "text": ctx.response_text}
                yield f"event: response.output_text.done\ndata: {fast_dumps(done_evt)}\n\n"

                stream_output_items: list[dict[str, Any]] = [
                    {
                        "id": msg_id,
                        "type": "message",
                        "status": "completed",
                        "role": "assistant",
                        "content": [{"type": "output_text", "text": ctx.response_text, "annotations": []}],
                    }
                ]
                for idx in sorted(stream_tool_calls.keys()):
                    entry = stream_tool_calls[idx]
                    fc_item = {
                        "id": entry["id"],
                        "type": "function_call",
                        "status": "completed",
                        "call_id": entry["call_id"],
                        "name": entry["name"],
                        "arguments": entry["arguments"] or "{}",
                    }
                    stream_output_items.append(fc_item)
                    item_done_evt = {
                        "type": "response.output_item.done",
                        "output_index": idx + 1,
                        "item": fc_item,
                    }
                    yield f"event: response.output_item.done\ndata: {fast_dumps(item_done_evt)}\n\n"

                finalized = True
                fin_t = _schedule_detached_ext_finalize(ctx)
                await asyncio.shield(fin_t)
                completed_evt = {
                    "type": "response.completed",
                    "response": {
                        "id": resp_id,
                        "object": "response",
                        "created_at": created_ts,
                        "status": "completed",
                        "model": body.model,
                        "output": stream_output_items,
                        "output_text": ctx.response_text,
                        "usage": {
                            "input_tokens": ctx.prompt_tokens,
                            "output_tokens": ctx.completion_tokens,
                            "total_tokens": ctx.prompt_tokens + ctx.completion_tokens,
                        },
                    },
                }
                yield f"event: response.completed\ndata: {fast_dumps(completed_evt)}\n\n"
            except (asyncio.CancelledError, GeneratorExit):
                if not finalized:
                    ctx.status_code = 499
                    ctx.add_tag("client_disconnected")
                raise
            except Exception as exc:
                ctx.status_code = getattr(exc, "status_code", 502) or 502
                err_evt = {"type": "error", "error": {"message": str(exc)}}
                yield f"event: error\ndata: {fast_dumps(err_evt)}\n\n"
            finally:
                if not finalized:
                    fin_t = _schedule_detached_ext_finalize(ctx)
                    try:
                        await asyncio.shield(fin_t)
                    except BaseException:
                        pass

        return StreamingResponse(_sse_gen(), media_type="text/event-stream")

    try:
        text = await execute_non_stream_with_fallback(ctx)
        await plugin_manager.run_after_response(ctx)
    except (PluginBlockError, UpstreamError) as exc:
        ctx.status_code = exc.status_code
        await plugin_manager.run_on_error(ctx, exc)
        await plugin_manager.run_after_response(ctx)
        return build_openai_error_response(
            status_code=exc.status_code,
            code=getattr(exc, "error_code", "upstream_error"),
            message=exc.message,
            request_id=ctx.request_id,
            source="upstream" if isinstance(exc, UpstreamError) else "plugin",
        )
    finally:
        auth_quota_plugin.release_for_ctx(ctx)

    output_items: list[dict[str, Any]] = [
        {
            "id": msg_id,
            "type": "message",
            "status": "completed",
            "role": "assistant",
            "content": [{"type": "output_text", "text": text, "annotations": []}],
        }
    ]
    for tc in ctx.response_tool_calls:
        fn = (tc.get("function") or {}) if isinstance(tc, dict) else {}
        output_items.append(
            {
                "id": tc.get("id") or f"fc_{uuid.uuid4().hex[:10]}",
                "type": "function_call",
                "call_id": tc.get("id") or f"call_{uuid.uuid4().hex[:10]}",
                "name": fn.get("name") or "",
                "arguments": fn.get("arguments") or "{}",
            }
        )

    return JSONResponse(
        content={
            "id": resp_id,
            "object": "response",
            "created_at": created_ts,
            "status": "completed",
            "model": body.model,
            "output": output_items,
            "output_text": text,
            "usage": {
                "input_tokens": ctx.prompt_tokens,
                "output_tokens": ctx.completion_tokens,
                "total_tokens": ctx.prompt_tokens + ctx.completion_tokens,
            },
        },
        headers={"X-OmniGate-Request-Id": ctx.request_id},
    )


# ==================== 2. GOOGLE GEMINI NATIVE API (/v1beta/models/{model}:{action}) ====================


@ext_protocols_router.post("/v1beta/models/{model_action:path}")
async def gemini_native_generate_content(
    model_action: str,
    request: Request,
    key: str | None = Query(default=None),
    alt: str | None = Query(default=None),
    x_goog_api_key: str | None = Header(default=None, alias="x-goog-api-key"),
    authorization: str | None = Header(default=None),
    x_omnigate_user: str | None = Header(default=None, alias="X-OmniGate-User"),
    db: AsyncSession = Depends(get_db),
):
    if ":" not in model_action:
        return JSONResponse(status_code=400, content={"error": {"code": 400, "message": "路径格式应为 /v1beta/models/{model}:generateContent", "status": "INVALID_ARGUMENT"}})
    model_name, action = model_action.rsplit(":", 1)
    model_name = model_name.strip()
    action = action.strip()
    if action not in {"generateContent", "streamGenerateContent"}:
        return JSONResponse(status_code=404, content={"error": {"code": 404, "message": f"不支持的 Gemini 动作: {action}", "status": "NOT_FOUND"}})
    is_stream = action == "streamGenerateContent"

    try:
        raw_body = await request.json()
        if not isinstance(raw_body, dict):
            raise ValueError("JSON body must be an object")
    except Exception:
        return JSONResponse(status_code=400, content={"error": {"code": 400, "message": "请求体必须为合法 JSON 对象", "status": "INVALID_ARGUMENT"}})

    app_key = _extract_bearer_or_header(authorization, x_goog_api_key, key)
    messages, temperature, max_tokens, extra = gemini_to_openai_request(raw_body)
    ctx = PluginContext(
        api_key=app_key,
        logical_model=model_name,
        messages=messages,
        stream=is_stream,
        temperature=temperature,
        max_tokens=max_tokens,
        extra_params=extra,
        client_ip=extract_client_ip(request),
        caller_user=(x_omnigate_user or "").strip()[:120],
        db=db,
    )
    ctx.add_tag("gemini_protocol")

    try:
        await plugin_manager.run_before_request(ctx)
    except PluginBlockError as exc:
        ctx.status_code = exc.status_code
        try:
            await plugin_manager.run_on_error(ctx, exc)
            await plugin_manager.run_after_response(ctx)
        finally:
            auth_quota_plugin.release_for_ctx(ctx)
        return JSONResponse(
            status_code=exc.status_code,
            content={"error": {"code": exc.status_code, "message": exc.message, "status": exc.error_code.upper()}},
            headers={"X-OmniGate-Request-Id": ctx.request_id},
        )
    except BaseException:
        auth_quota_plugin.release_for_ctx(ctx)
        raise

    if is_stream:

        async def _gem_sse() -> AsyncGenerator[str, None]:
            finalized = False
            emitted_finish = False
            try:
                async for delta in execute_stream_with_fallback(ctx):
                    if delta.content or delta.reasoning_content or delta.tool_calls or delta.finish_reason:
                        if delta.finish_reason:
                            emitted_finish = True
                        chunk_resp = openai_result_to_gemini_response(
                            model=model_name,
                            text=delta.content,
                            reasoning=delta.reasoning_content,
                            tool_calls=delta.tool_calls,
                            finish_reason=delta.finish_reason,
                            prompt_tokens=ctx.prompt_tokens,
                            completion_tokens=ctx.completion_tokens,
                        )
                        yield f"data: {fast_dumps(chunk_resp)}\n\n"
                finalized = True
                fin_t = _schedule_detached_ext_finalize(ctx)
                await asyncio.shield(fin_t)
                if not emitted_finish:
                    final_chunk = openai_result_to_gemini_response(
                        model=model_name,
                        text="",
                        finish_reason=ctx.finish_reason or "stop",
                        prompt_tokens=ctx.prompt_tokens,
                        completion_tokens=ctx.completion_tokens,
                    )
                    yield f"data: {fast_dumps(final_chunk)}\n\n"
            except (asyncio.CancelledError, GeneratorExit):
                if not finalized:
                    ctx.status_code = 499
                    ctx.add_tag("client_disconnected")
                raise
            except Exception as exc:
                ctx.status_code = getattr(exc, "status_code", 502) or 502
                yield f"data: {fast_dumps({'error': {'code': ctx.status_code, 'message': str(exc)}})}\n\n"
            finally:
                if not finalized:
                    fin_t = _schedule_detached_ext_finalize(ctx)
                    try:
                        await asyncio.shield(fin_t)
                    except BaseException:
                        pass

        return StreamingResponse(_gem_sse(), media_type="text/event-stream")

    try:
        text = await execute_non_stream_with_fallback(ctx)
        await plugin_manager.run_after_response(ctx)
    except (PluginBlockError, UpstreamError) as exc:
        ctx.status_code = exc.status_code
        await plugin_manager.run_on_error(ctx, exc)
        await plugin_manager.run_after_response(ctx)
        return JSONResponse(
            status_code=exc.status_code,
            content={"error": {"code": exc.status_code, "message": exc.message, "status": "INTERNAL"}},
            headers={"X-OmniGate-Request-Id": ctx.request_id},
        )
    finally:
        auth_quota_plugin.release_for_ctx(ctx)

    return JSONResponse(
        content=openai_result_to_gemini_response(
            model=model_name,
            text=text,
            reasoning=ctx.response_reasoning,
            tool_calls=ctx.response_tool_calls,
            finish_reason=ctx.finish_reason,
            prompt_tokens=ctx.prompt_tokens,
            completion_tokens=ctx.completion_tokens,
        ),
        headers={"X-OmniGate-Request-Id": ctx.request_id},
    )


# ==================== 3. MULTIMODAL MEDIA ENDPOINTS (IMAGES / SPEECH / TRANSCRIPTIONS) ====================


class ImageGenerationRequest(BaseModel):
    model_config = ConfigDict(extra="allow")

    model: str = "chat-fast"
    prompt: str = Field(..., min_length=1)
    n: int = Field(default=1, ge=1, le=4)
    size: str = "1024x1024"
    response_format: str = "b64_json"


class AudioSpeechRequest(BaseModel):
    model_config = ConfigDict(extra="allow")

    model: str = "chat-fast"
    input: str = Field(..., min_length=1)
    voice: str = "alloy"
    response_format: str = "wav"


@ext_protocols_router.post("/v1/images/generations")
async def openai_images_generations(
    body: ImageGenerationRequest,
    request: Request,
    authorization: str | None = Header(default=None),
    x_omnigate_user: str | None = Header(default=None, alias="X-OmniGate-User"),
    db: AsyncSession = Depends(get_db),
):
    app_key = _extract_bearer_or_header(authorization)
    req_dump = body.model_dump()
    ctx = PluginContext(
        api_key=app_key,
        logical_model=body.model,
        messages=[{"role": "user", "content": body.prompt}],
        extra_params={"_skip_response_cache": True, "_skip_quality_eval": True, "_skip_downgrade": True},
        raw_request_body=req_dump,
        billing_metrics={
            "image_count": body.n,
            "resolution": str(req_dump.get("size") or req_dump.get("resolution") or "1024x1024").lower(),
            "quality": str(req_dump.get("quality") or "standard").lower(),
            "request_count": 1,
        },
        client_ip=extract_client_ip(request),
        caller_user=(x_omnigate_user or "").strip()[:120],
        db=db,
    )
    ctx.add_tag("images")
    try:
        await plugin_manager.run_before_request(ctx)
        candidates = ctx.route_candidates or ([ctx.selected_candidate] if ctx.selected_candidate else [])
        if not candidates:
            raise UpstreamError(503, f"模型 {body.model} 无可用路由候选", "gateway")
        last_err: Exception | None = None
        for cand in candidates:
            ctx.selected_candidate = cand
            adapter = provider_registry.get(cand.provider.adapter_type)
            if adapter.is_mock_mode(cand.provider):
                mock_resp = {
                    "created": int(time.time()),
                    "data": [{"b64_json": _MOCK_PNG_B64, "revised_prompt": body.prompt} for _ in range(body.n)],
                }
                ctx.raw_response_body = mock_resp
                ctx.billing_metrics["image_count"] = len(mock_resp["data"])
                ctx.prompt_tokens = max(1, len(body.prompt) // 2)
                ctx.completion_tokens = 256 * body.n
                await plugin_manager.run_after_response(ctx)
                return JSONResponse(
                    content=mock_resp,
                    headers={"X-OmniGate-Request-Id": ctx.request_id},
                )
            bk = breaker_key_for_api_key(cand.provider.name, cand.key_label)
            t0 = time.monotonic()
            url = adapter.resolve_endpoint(
                cand.provider,
                "images",
                cand.provider_model.upstream_model,
                model_override=getattr(cand.provider_model, "upstream_endpoint_override", ""),
            )
            try:
                await validate_upstream_base_url_async(url, cand.provider.adapter_type)
            except HTTPException as exc:
                raise UpstreamError(403, str(exc.detail), cand.display_target, non_retryable=True) from exc
            headers = adapter.build_headers(cand.provider, cand.api_key_secret)
            payload = {**req_dump, "model": cand.provider_model.upstream_model}
            try:
                resp = await get_http_client().post(url, headers=headers, json=payload, timeout=httpx.Timeout(cand.provider.timeout_sec))
                if resp.status_code >= 400:
                    if resp.status_code >= 500 or resp.status_code == 429:
                        circuit_breakers.record_failure(bk)
                        adaptive_router.record_outcome(cand.provider_model.id, (time.monotonic() - t0) * 1000, False)
                    last_err = UpstreamError(resp.status_code, resp.text[:300], cand.display_target)
                    continue
                resp_json = resp.json()
            except (httpx.HTTPError, ValueError) as exc:
                circuit_breakers.record_failure(bk)
                adaptive_router.record_outcome(cand.provider_model.id, (time.monotonic() - t0) * 1000, False)
                last_err = UpstreamError(502, f"上游图像接口调用异常: {exc}", cand.display_target)
                continue
            circuit_breakers.record_success(bk)
            ctx.raw_response_body = resp_json if isinstance(resp_json, dict) else {}
            if isinstance(resp_json, dict) and isinstance(resp_json.get("data"), list):
                ctx.billing_metrics["image_count"] = len(resp_json["data"])
            ctx.prompt_tokens = max(1, len(body.prompt) // 2)
            ctx.completion_tokens = 256 * int(ctx.billing_metrics.get("image_count") or body.n)
            await plugin_manager.run_after_response(ctx)
            return JSONResponse(content=resp_json, headers={"X-OmniGate-Request-Id": ctx.request_id})
        raise last_err or UpstreamError(502, "所有上游图像生成渠道均失败", "gateway")
    except (PluginBlockError, UpstreamError) as exc:
        ctx.status_code = exc.status_code
        await plugin_manager.run_on_error(ctx, exc)
        await plugin_manager.run_after_response(ctx)
        return build_openai_error_response(
            status_code=exc.status_code,
            code=getattr(exc, "error_code", "image_generation_error"),
            message=exc.message,
            request_id=ctx.request_id,
            source="upstream" if isinstance(exc, UpstreamError) else "plugin",
        )
    finally:
        auth_quota_plugin.release_for_ctx(ctx)


@ext_protocols_router.post("/v1/audio/speech")
async def openai_audio_speech(
    body: AudioSpeechRequest,
    request: Request,
    authorization: str | None = Header(default=None),
    x_omnigate_user: str | None = Header(default=None, alias="X-OmniGate-User"),
    db: AsyncSession = Depends(get_db),
):
    app_key = _extract_bearer_or_header(authorization)
    req_dump = body.model_dump()
    ctx = PluginContext(
        api_key=app_key,
        logical_model=body.model,
        messages=[{"role": "user", "content": body.input}],
        extra_params={"_skip_response_cache": True, "_skip_quality_eval": True, "_skip_downgrade": True},
        raw_request_body=req_dump,
        billing_metrics={
            "char_count": len(body.input),
            "voice": body.voice,
            "response_format": body.response_format,
            "request_count": 1,
        },
        client_ip=extract_client_ip(request),
        caller_user=(x_omnigate_user or "").strip()[:120],
        db=db,
    )
    ctx.add_tag("audio_speech")
    try:
        await plugin_manager.run_before_request(ctx)
        candidates = ctx.route_candidates or ([ctx.selected_candidate] if ctx.selected_candidate else [])
        if not candidates:
            raise UpstreamError(503, f"模型 {body.model} 无可用路由候选", "gateway")
        last_err: Exception | None = None
        for cand in candidates:
            ctx.selected_candidate = cand
            adapter = provider_registry.get(cand.provider.adapter_type)
            if adapter.is_mock_mode(cand.provider):
                wav_data = _minimal_silent_wav_bytes()
                ctx.billing_metrics["audio_bytes"] = len(wav_data)
                ctx.billing_metrics["duration_sec"] = estimate_audio_duration_sec(wav_data, "audio/wav", "speech.wav")
                ctx.prompt_tokens = max(1, len(body.input) // 2)
                ctx.completion_tokens = max(1, len(body.input) // 2)
                await plugin_manager.run_after_response(ctx)
                return Response(
                    content=wav_data,
                    media_type="audio/wav",
                    headers={"X-OmniGate-Request-Id": ctx.request_id},
                )
            bk = breaker_key_for_api_key(cand.provider.name, cand.key_label)
            t0 = time.monotonic()
            url = adapter.resolve_endpoint(
                cand.provider,
                "audio_speech",
                cand.provider_model.upstream_model,
                model_override=getattr(cand.provider_model, "upstream_endpoint_override", ""),
            )
            try:
                await validate_upstream_base_url_async(url, cand.provider.adapter_type)
            except HTTPException as exc:
                raise UpstreamError(403, str(exc.detail), cand.display_target, non_retryable=True) from exc
            headers = adapter.build_headers(cand.provider, cand.api_key_secret)
            payload = {**req_dump, "model": cand.provider_model.upstream_model}
            try:
                resp = await get_http_client().post(url, headers=headers, json=payload, timeout=httpx.Timeout(cand.provider.timeout_sec))
                if resp.status_code >= 400:
                    if resp.status_code >= 500 or resp.status_code == 429:
                        circuit_breakers.record_failure(bk)
                        adaptive_router.record_outcome(cand.provider_model.id, (time.monotonic() - t0) * 1000, False)
                    last_err = UpstreamError(resp.status_code, resp.text[:300], cand.display_target)
                    continue
            except httpx.HTTPError as exc:
                circuit_breakers.record_failure(bk)
                adaptive_router.record_outcome(cand.provider_model.id, (time.monotonic() - t0) * 1000, False)
                last_err = UpstreamError(502, f"上游语音合成接口异常: {exc}", cand.display_target)
                continue
            circuit_breakers.record_success(bk)
            resp_ct = resp.headers.get("content-type", "audio/mpeg")
            ctx.billing_metrics["audio_bytes"] = len(resp.content)
            ctx.billing_metrics["duration_sec"] = estimate_audio_duration_sec(resp.content, resp_ct, f"speech.{body.response_format}")
            ctx.prompt_tokens = max(1, len(body.input) // 2)
            ctx.completion_tokens = max(1, len(resp.content) // 512)
            await plugin_manager.run_after_response(ctx)
            return Response(
                content=resp.content,
                media_type=resp_ct,
                headers={"X-OmniGate-Request-Id": ctx.request_id},
            )
        raise last_err or UpstreamError(502, "所有上游语音合成渠道均失败", "gateway")
    except (PluginBlockError, UpstreamError) as exc:
        ctx.status_code = exc.status_code
        await plugin_manager.run_on_error(ctx, exc)
        await plugin_manager.run_after_response(ctx)
        return build_openai_error_response(
            status_code=exc.status_code,
            code=getattr(exc, "error_code", "audio_speech_error"),
            message=exc.message,
            request_id=ctx.request_id,
            source="upstream" if isinstance(exc, UpstreamError) else "plugin",
        )
    finally:
        auth_quota_plugin.release_for_ctx(ctx)


@ext_protocols_router.post("/v1/audio/transcriptions")
async def openai_audio_transcriptions(
    request: Request,
    authorization: str | None = Header(default=None),
    x_omnigate_user: str | None = Header(default=None, alias="X-OmniGate-User"),
    db: AsyncSession = Depends(get_db),
):
    app_key = _extract_bearer_or_header(authorization)
    ctype = (request.headers.get("content-type") or "").lower()
    model_name = "chat-fast"
    file_name = "audio.wav"
    file_bytes = b""
    file_mime = "audio/wav"
    extra_fields: dict[str, str] = {}

    if "application/json" in ctype:
        try:
            body_json = await request.json()
            if not isinstance(body_json, dict):
                raise ValueError("请求体必须为 JSON 对象")
            model_name = str(body_json.get("model") or "chat-fast")
            file_name = str(body_json.get("filename") or "audio.wav")
            raw_b64 = str(body_json.get("file_base64") or "").strip()
            file_bytes = base64.b64decode(raw_b64, validate=True) if raw_b64 else b"mock-audio"
        except Exception as exc:
            return build_openai_error_response(
                status_code=400,
                code="invalid_request",
                message=f"语音转写 JSON 或 file_base64 参数不合法：{exc}",
                source="gateway",
            )
    elif "multipart/form-data" in ctype:
        # Zero-extra-dependency stdlib multipart/form-data parser (no python-multipart required)
        from email.parser import BytesParser
        from email.policy import default as email_default

        raw_body = await request.body()
        raw_ct = request.headers.get("content-type") or "multipart/form-data"
        mime_blob = f"Content-Type: {raw_ct}\r\nMIME-Version: 1.0\r\n\r\n".encode("utf-8") + raw_body
        parsed_msg = BytesParser(policy=email_default).parsebytes(mime_blob)
        if parsed_msg.is_multipart():
            for part in parsed_msg.iter_parts():
                disp_name = part.get_param("name", header="content-disposition")
                disp_fname = part.get_param("filename", header="content-disposition")
                payload_b = part.get_payload(decode=True) or b""
                if disp_name == "file" or disp_fname:
                    file_name = str(disp_fname or "audio.wav")
                    file_mime = part.get_content_type() or "audio/wav"
                    file_bytes = payload_b
                elif disp_name == "model":
                    model_name = payload_b.decode("utf-8", errors="ignore").strip() or "chat-fast"
                elif disp_name:
                    extra_fields[str(disp_name)] = payload_b.decode("utf-8", errors="ignore").strip()
    else:
        file_bytes = await request.body()

    est_duration = estimate_audio_duration_sec(file_bytes, file_mime, file_name)
    ctx = PluginContext(
        api_key=app_key,
        logical_model=model_name,
        messages=[{"role": "user", "content": f"[audio:{file_name} ({len(file_bytes)} bytes)]"}],
        extra_params={"_skip_response_cache": True, "_skip_quality_eval": True, "_skip_downgrade": True},
        raw_request_body={"model": model_name, "filename": file_name, "mime_type": file_mime, **extra_fields},
        billing_metrics={
            "audio_bytes": len(file_bytes),
            "duration_sec": est_duration,
            "request_count": 1,
        },
        client_ip=extract_client_ip(request),
        caller_user=(x_omnigate_user or "").strip()[:120],
        db=db,
    )
    ctx.add_tag("audio_transcription")
    try:
        await plugin_manager.run_before_request(ctx)
        candidates = ctx.route_candidates or ([ctx.selected_candidate] if ctx.selected_candidate else [])
        if not candidates:
            raise UpstreamError(503, f"模型 {model_name} 无可用路由候选", "gateway")
        last_err: Exception | None = None
        for cand in candidates:
            ctx.selected_candidate = cand
            adapter = provider_registry.get(cand.provider.adapter_type)
            if adapter.is_mock_mode(cand.provider):
                mock_text = f"【OmniGate Mock 转写】已接收音频 {file_name}（{len(file_bytes)} 字节）。"
                mock_resp = {"text": mock_text, "duration": est_duration}
                ctx.raw_response_body = mock_resp
                ctx.billing_metrics["char_count"] = len(mock_text)
                ctx.prompt_tokens = max(1, len(file_bytes) // 512)
                ctx.completion_tokens = max(1, len(mock_text) // 2)
                await plugin_manager.run_after_response(ctx)
                return JSONResponse(content=mock_resp, headers={"X-OmniGate-Request-Id": ctx.request_id})
            bk = breaker_key_for_api_key(cand.provider.name, cand.key_label)
            t0 = time.monotonic()
            url = adapter.resolve_endpoint(
                cand.provider,
                "audio_transcriptions",
                cand.provider_model.upstream_model,
                model_override=getattr(cand.provider_model, "upstream_endpoint_override", ""),
            )
            try:
                await validate_upstream_base_url_async(url, cand.provider.adapter_type)
            except HTTPException as exc:
                raise UpstreamError(403, str(exc.detail), cand.display_target, non_retryable=True) from exc
            headers = {
                k: v for k, v in adapter.build_headers(cand.provider, cand.api_key_secret).items() if k.lower() != "content-type"
            }
            data_fields = {**extra_fields, "model": cand.provider_model.upstream_model}
            files = {"file": (file_name, file_bytes, file_mime)}
            try:
                resp = await get_http_client().post(
                    url, headers=headers, data=data_fields, files=files, timeout=httpx.Timeout(cand.provider.timeout_sec)
                )
                if resp.status_code >= 400:
                    if resp.status_code >= 500 or resp.status_code == 429:
                        circuit_breakers.record_failure(bk)
                        adaptive_router.record_outcome(cand.provider_model.id, (time.monotonic() - t0) * 1000, False)
                    last_err = UpstreamError(resp.status_code, resp.text[:300], cand.display_target)
                    continue
                out_json = resp.json() if "json" in (resp.headers.get("content-type") or "").lower() else {"text": resp.text}
            except (httpx.HTTPError, ValueError) as exc:
                circuit_breakers.record_failure(bk)
                adaptive_router.record_outcome(cand.provider_model.id, (time.monotonic() - t0) * 1000, False)
                last_err = UpstreamError(502, f"上游语音转写接口异常: {exc}", cand.display_target)
                continue
            circuit_breakers.record_success(bk)
            ctx.prompt_tokens = max(1, len(file_bytes) // 512)
            if isinstance(out_json, dict):
                ctx.raw_response_body = out_json
                if out_json.get("duration") is not None:
                    try:
                        ctx.billing_metrics["duration_sec"] = float(out_json["duration"])
                    except (TypeError, ValueError):
                        pass
                ctx.billing_metrics["char_count"] = len(str(out_json.get("text") or ""))
            ctx.completion_tokens = max(1, len(str(out_json.get("text") or "")) // 2)
            await plugin_manager.run_after_response(ctx)
            return JSONResponse(content=out_json, headers={"X-OmniGate-Request-Id": ctx.request_id})
        raise last_err or UpstreamError(502, "所有上游语音转写渠道均失败", "gateway")
    except (PluginBlockError, UpstreamError) as exc:
        ctx.status_code = exc.status_code
        await plugin_manager.run_on_error(ctx, exc)
        await plugin_manager.run_after_response(ctx)
        return build_openai_error_response(
            status_code=exc.status_code,
            code=getattr(exc, "error_code", "audio_transcription_error"),
            message=exc.message,
            request_id=ctx.request_id,
            source="upstream" if isinstance(exc, UpstreamError) else "plugin",
        )
    finally:
        auth_quota_plugin.release_for_ctx(ctx)


class VideoGenerationRequest(BaseModel):
    model_config = ConfigDict(extra="allow")

    model: str = Field(..., min_length=1, max_length=160)
    prompt: str = Field(default="", max_length=16000)
    resolution: str = Field(default="720p", max_length=40)
    duration: float = Field(default=5.0, gt=0.0, le=300.0)
    wait: bool | None = None
    sync_wait_timeout: float | None = Field(default=None, gt=0.0, le=60.0)
    async_mode: str | None = None


async def _authenticate_task_app_key(
    db: AsyncSession,
    authorization: str | None,
    request: Request,
) -> VirtualKey:
    """Authenticate an App Key for async task poll/cancel endpoints with full active/expiry/IP checks."""
    from datetime import datetime, timezone
    from sqlalchemy import or_, select

    raw_key = _extract_bearer_or_header(authorization)
    if not raw_key or raw_key.startswith("sha256:"):
        raise HTTPException(status_code=401, detail="缺少或无效的 Authorization Bearer 应用 App Key")
    key_h = hash_app_key(raw_key)
    key_rec = (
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
    if key_rec is None:
        raise HTTPException(status_code=401, detail="无效的应用 App Key")

    is_primary = (
        (key_rec.key_hash and key_rec.key_hash == key_h)
        or key_rec.key_value == raw_key
        or key_rec.key_value == f"sha256:{key_h}"
    )
    now_utc = datetime.now(timezone.utc)
    if not is_primary and getattr(key_rec, "secondary_key_hash", "") == key_h:
        sec_exp = getattr(key_rec, "secondary_key_expires_at", None)
        if sec_exp is None:
            raise HTTPException(status_code=401, detail="旧 App Key 已失效，请切换至新 Key")
        if sec_exp.tzinfo is None:
            sec_exp = sec_exp.replace(tzinfo=timezone.utc)
        if sec_exp <= now_utc:
            raise HTTPException(status_code=401, detail="旧 App Key 宽限期已过，请切换至新 Key")

    if not key_rec.active:
        raise HTTPException(status_code=401, detail=f"应用「{key_rec.name}」已被禁用")
    if key_rec.expires_at is not None:
        exp = key_rec.expires_at
        if exp.tzinfo is None:
            exp = exp.replace(tzinfo=timezone.utc)
        if exp <= now_utc:
            raise HTTPException(status_code=401, detail=f"应用「{key_rec.name}」的 App Key 已过期")
    if (key_rec.ip_whitelist or "").strip():
        client_ip = extract_client_ip(request)
        if not _is_ip_allowed(client_ip, key_rec.ip_whitelist):
            raise HTTPException(status_code=403, detail=f"来源 IP ({client_ip or 'unknown'}) 不在应用访问白名单内")
    return key_rec


@ext_protocols_router.post("/v1/videos/generations")
async def openai_videos_generations(
    body: VideoGenerationRequest,
    request: Request,
    authorization: str | None = Header(default=None),
    x_omnigate_user: str | None = Header(default=None, alias="X-OmniGate-User"),
    x_omnigate_trace_id: str | None = Header(default=None, alias="X-OmniGate-Trace-Id"),
    x_omnigate_tags: str | None = Header(default=None, alias="X-OmniGate-Tags"),
    x_omnigate_async: str | None = Header(default=None, alias="X-OmniGate-Async"),
    x_omnigate_wait: str | None = Header(default=None, alias="X-OmniGate-Wait"),
    x_omnigate_wait_timeout: str | None = Header(default=None, alias="X-OmniGate-Wait-Timeout"),
    db: AsyncSession = Depends(get_db),
):
    """统一视频生成代理端点（支持同步直传与异步任务提交/两阶段预扣结算/Sync-over-Async）。"""
    app_key = _extract_bearer_or_header(authorization)
    req_dump = body.model_dump(exclude_none=True)
    resolution = str(req_dump.get("resolution") or req_dump.get("size") or "720p").strip().lower() or "720p"
    duration_sec = float(req_dump.get("duration") or 5.0)
    ctx = PluginContext(
        api_key=app_key,
        logical_model=body.model,
        messages=[{"role": "user", "content": body.prompt or f"[video:{resolution} {duration_sec}s]"}],
        extra_params={"_skip_response_cache": True, "_skip_quality_eval": True, "_skip_downgrade": True},
        raw_request_body=req_dump,
        billing_metrics={
            "resolution": resolution,
            "duration_sec": duration_sec,
            "request_count": 1,
        },
        client_ip=extract_client_ip(request),
        caller_user=(x_omnigate_user or "").strip()[:120],
        caller_trace_id=(x_omnigate_trace_id or "").strip()[:120],
        cost_tags=(x_omnigate_tags or "").strip()[:255],
        db=db,
    )
    ctx.add_tag("videos")
    try:
        await plugin_manager.run_before_request(ctx)
        candidates = ctx.route_candidates or ([ctx.selected_candidate] if ctx.selected_candidate else [])
        if not candidates:
            raise UpstreamError(503, f"模型 {body.model} 无可用路由候选", "gateway")

        first_exec_cfg = parse_execution_config(getattr(candidates[0].provider_model, "execution_config_json", None))
        model_exec_mode = str(first_exec_cfg.get("execution_mode") or "sync").strip().lower()
        hdr_async_true = (x_omnigate_async or "").strip().lower() in {"1", "true", "yes"}
        hdr_wait_val = (x_omnigate_wait or "").strip().lower()

        is_async_dispatch = model_exec_mode == "async" or (hdr_async_true and bool(first_exec_cfg))
        if is_async_dispatch:
            wait_override: bool | None = body.wait
            if body.async_mode:
                am = body.async_mode.strip().lower()
                if am == "sync_wait":
                    wait_override = True
                elif am == "async_only":
                    wait_override = False
            if wait_override is None and hdr_wait_val in {"1", "true", "yes"}:
                wait_override = True
            elif wait_override is None and hdr_wait_val in {"0", "false", "no"}:
                wait_override = False

            wait_timeout_override = body.sync_wait_timeout
            if wait_timeout_override is None and x_omnigate_wait_timeout:
                try:
                    wait_timeout_override = max(0.5, min(60.0, float(x_omnigate_wait_timeout)))
                except ValueError:
                    wait_timeout_override = None

            status_code, resp_payload, resp_headers = await submit_async_video_task(
                ctx,
                req_dump,
                wait_override=wait_override,
                wait_timeout_override=wait_timeout_override,
                force_async_header=hdr_async_true,
            )
            return JSONResponse(status_code=status_code, content=resp_payload, headers=resp_headers)

        last_err: Exception | None = None
        for cand in candidates:
            ctx.selected_candidate = cand
            adapter = provider_registry.get(cand.provider.adapter_type)
            if adapter.is_mock_mode(cand.provider):
                est_video_tokens = max(1000, int(duration_sec * (50000 if "1080" in resolution else 25000)))
                mock_resp = {
                    "id": f"vid_{ctx.request_id}",
                    "object": "video.generation",
                    "status": "succeeded",
                    "created": int(time.time()),
                    "model": cand.provider_model.upstream_model,
                    "video_meta": {"resolution": resolution, "duration": duration_sec},
                    "usage": {"video_tokens": est_video_tokens, "total_tokens": est_video_tokens},
                    "data": [{"url": f"https://mock.omnigate.local/videos/{ctx.request_id}.mp4"}],
                }
                ctx.raw_response_body = mock_resp
                ctx.billing_metrics["video_tokens"] = est_video_tokens
                ctx.prompt_tokens = max(1, len(body.prompt) // 2)
                ctx.completion_tokens = est_video_tokens
                await plugin_manager.run_after_response(ctx)
                return JSONResponse(content=mock_resp, headers={"X-OmniGate-Request-Id": ctx.request_id})
            bk = breaker_key_for_api_key(cand.provider.name, cand.key_label)
            t0 = time.monotonic()
            url = adapter.resolve_endpoint(
                cand.provider,
                "videos",
                cand.provider_model.upstream_model,
                model_override=getattr(cand.provider_model, "upstream_endpoint_override", ""),
            )
            try:
                await validate_upstream_base_url_async(url, cand.provider.adapter_type)
            except HTTPException as exc:
                raise UpstreamError(403, str(exc.detail), cand.display_target, non_retryable=True) from exc
            headers = adapter.build_headers(cand.provider, cand.api_key_secret)
            payload = {**req_dump, "model": cand.provider_model.upstream_model}
            try:
                resp = await get_http_client().post(
                    url, headers=headers, json=payload, timeout=httpx.Timeout(cand.provider.timeout_sec)
                )
                if resp.status_code >= 400:
                    if resp.status_code >= 500 or resp.status_code == 429:
                        circuit_breakers.record_failure(bk)
                        adaptive_router.record_outcome(cand.provider_model.id, (time.monotonic() - t0) * 1000, False)
                    last_err = UpstreamError(resp.status_code, resp.text[:300], cand.display_target)
                    continue
                resp_json = resp.json() if "json" in (resp.headers.get("content-type") or "").lower() else {"raw": resp.text}
            except (httpx.HTTPError, ValueError) as exc:
                circuit_breakers.record_failure(bk)
                adaptive_router.record_outcome(cand.provider_model.id, (time.monotonic() - t0) * 1000, False)
                last_err = UpstreamError(502, f"上游视频生成接口调用异常: {exc}", cand.display_target)
                continue
            circuit_breakers.record_success(bk)
            if isinstance(resp_json, dict):
                ctx.raw_response_body = resp_json
                v_meta = resp_json.get("video_meta") if isinstance(resp_json.get("video_meta"), dict) else {}
                if v_meta.get("resolution") or resp_json.get("resolution"):
                    ctx.billing_metrics["resolution"] = str(v_meta.get("resolution") or resp_json.get("resolution")).strip().lower()
                if v_meta.get("duration") is not None or resp_json.get("duration") is not None:
                    try:
                        ctx.billing_metrics["duration_sec"] = float(
                            v_meta.get("duration") if v_meta.get("duration") is not None else resp_json.get("duration")
                        )
                    except (TypeError, ValueError):
                        pass
                usage = resp_json.get("usage") if isinstance(resp_json.get("usage"), dict) else {}
                v_tok = int(usage.get("video_tokens") or usage.get("total_tokens") or 0)
                if v_tok > 0:
                    ctx.billing_metrics["video_tokens"] = v_tok
                ctx.prompt_tokens = int(usage.get("prompt_tokens") or max(1, len(body.prompt) // 2))
                ctx.completion_tokens = int(usage.get("completion_tokens") or v_tok or 0)
            else:
                ctx.prompt_tokens = max(1, len(body.prompt) // 2)
                ctx.completion_tokens = 0
            await plugin_manager.run_after_response(ctx)
            return JSONResponse(content=resp_json, headers={"X-OmniGate-Request-Id": ctx.request_id})
        raise last_err or UpstreamError(502, "所有上游视频生成渠道均失败", "gateway")
    except (PluginBlockError, UpstreamError) as exc:
        ctx.status_code = exc.status_code
        await plugin_manager.run_on_error(ctx, exc)
        await plugin_manager.run_after_response(ctx)
        return build_openai_error_response(
            status_code=exc.status_code,
            code=getattr(exc, "error_code", "video_generation_error"),
            message=exc.message,
            request_id=ctx.request_id,
            source="upstream" if isinstance(exc, UpstreamError) else "plugin",
        )
    finally:
        auth_quota_plugin.release_for_ctx(ctx)


@ext_protocols_router.get("/v1/videos/generations/{task_id}")
@ext_protocols_router.get("/v1/tasks/{task_id}")
async def get_async_video_task(
    task_id: str,
    request: Request,
    authorization: str | None = Header(default=None),
    db: AsyncSession = Depends(get_db),
):
    """查询异步多模态任务状态与最终生成结果（按 App Key 严格 IDOR 隔离，终态自动 CAS 结算）。"""
    key_rec = await _authenticate_task_app_key(db, authorization, request)
    payload = await poll_gateway_task(db, task_id, app_key_id=key_rec.id, is_admin=False)
    return JSONResponse(content=payload, headers={"X-OmniGate-Task-Id": task_id})


@ext_protocols_router.delete("/v1/videos/generations/{task_id}")
@ext_protocols_router.delete("/v1/tasks/{task_id}")
async def delete_async_video_task(
    task_id: str,
    request: Request,
    authorization: str | None = Header(default=None),
    db: AsyncSession = Depends(get_db),
):
    """取消进行中的异步多模态任务并原子释放预冻结预算。"""
    key_rec = await _authenticate_task_app_key(db, authorization, request)
    payload = await cancel_gateway_task(db, task_id, app_key_id=key_rec.id, is_admin=False)
    return JSONResponse(content=payload, headers={"X-OmniGate-Task-Id": task_id})


@ext_protocols_router.post("/v1/protocols/{protocol_name}")
async def custom_inbound_protocol_dispatch(
    protocol_name: str,
    request: Request,
    authorization: str | None = Header(default=None),
    x_api_key: str | None = Header(default=None, alias="x-api-key"),
    x_omnigate_user: str | None = Header(default=None, alias="X-OmniGate-User"),
    x_omnigate_trace_id: str | None = Header(default=None, alias="X-OmniGate-Trace-Id"),
    db: AsyncSession = Depends(get_db),
):
    """Generic ingress dispatcher for hot-reloaded external BaseInboundProtocolPlugin adapters."""
    from app.core.kernel import gateway_kernel
    from app.core.protocol_plugins import inbound_protocol_registry

    proto = inbound_protocol_registry.get(protocol_name)
    if proto is None or not inbound_protocol_registry.is_external(protocol_name):
        return build_openai_error_response(
            status_code=404,
            code="protocol_not_found",
            message=f"未找到可分发的扩展入站协议插件：{protocol_name}",
            source="gateway",
        )
    try:
        raw_body = await request.json()
        if not isinstance(raw_body, dict):
            raise ValueError("请求体必须为 JSON 对象")
        normalized = proto.normalize_request(raw_body, dict(request.headers))
        if not isinstance(normalized, dict):
            raise ValueError("协议插件 normalize_request 必须返回字典")
    except Exception as exc:
        return build_openai_error_response(
            status_code=400,
            code="invalid_protocol_request",
            message=f"扩展协议「{protocol_name}」请求解析失败：{exc}",
            source="gateway",
        )

    model_name = str(normalized.get("model") or "").strip()
    messages = normalized.get("messages")
    if not model_name or not isinstance(messages, list) or not messages:
        return build_openai_error_response(
            status_code=400,
            code="invalid_protocol_request",
            message=f"扩展协议「{protocol_name}」归一化后缺少必填 model 或 messages",
            source="gateway",
        )

    app_key = _extract_bearer_or_header(authorization, x_api_key)
    wants_stream = bool(normalized.get("stream", False)) and bool(getattr(proto, "streaming_supported", False))
    ctx = PluginContext(
        api_key=app_key,
        logical_model=model_name,
        messages=messages,
        stream=wants_stream,
        temperature=normalized.get("temperature"),
        max_tokens=normalized.get("max_tokens"),
        extra_params=dict(normalized.get("extra_params") or {}),
        raw_request_body=raw_body,
        billing_metrics=dict(normalized.get("billing_metrics") or {}),
        client_ip=extract_client_ip(request),
        caller_user=(x_omnigate_user or "").strip()[:120],
        caller_trace_id=(x_omnigate_trace_id or "").strip()[:120],
        db=db,
    )
    ctx.add_tag(f"protocol:{protocol_name}")

    try:
        await gateway_kernel.run_before_request_guarded(ctx)
    except PluginBlockError as exc:
        return build_openai_error_response(
            status_code=exc.status_code,
            code=getattr(exc, "error_code", "protocol_dispatch_error"),
            message=exc.message,
            request_id=ctx.request_id,
            source="plugin",
        )

    if wants_stream:

        async def _custom_sse_gen() -> AsyncGenerator[str, None]:
            finalized = False
            try:
                async for delta in execute_stream_with_fallback(ctx):
                    chunk_obj = proto.format_stream_chunk(
                        request_id=ctx.request_id,
                        model=ctx.logical_model,
                        delta_content=delta.content or "",
                        delta_reasoning=delta.reasoning_content or "",
                        tool_calls=delta.tool_calls,
                        finish_reason=delta.finish_reason,
                    )
                    if chunk_obj is not None:
                        yield f"data: {fast_dumps(chunk_obj)}\n\n"
                end_obj = proto.format_stream_chunk(
                    request_id=ctx.request_id,
                    model=ctx.logical_model,
                    delta_content="",
                    finish_reason=ctx.finish_reason or "stop",
                )
                if end_obj is not None:
                    yield f"data: {fast_dumps(end_obj)}\n\n"
                finalized = True
                await gateway_kernel.finalize_shielded(ctx, release_after=True)
                yield "data: [DONE]\n\n"
            except (asyncio.CancelledError, GeneratorExit):
                if not finalized:
                    ctx.status_code = 499
                    ctx.add_tag("client_disconnected")
                raise
            except (PluginBlockError, UpstreamError) as exc:
                ctx.status_code = exc.status_code
                yield f"data: {fast_dumps({'error': {'code': getattr(exc, 'error_code', 'protocol_stream_error'), 'message': exc.message}})}\n\n"
                yield "data: [DONE]\n\n"
            except Exception as exc:
                # B-10: Never record false HTTP 200 / bill / cache on unexpected protocol plugin stream crashes
                ctx.status_code = 500
                ctx.add_tag("internal_error")
                yield f"data: {fast_dumps({'error': {'code': 'protocol_stream_internal_error', 'message': str(exc)[:300]}})}\n\n"
                yield "data: [DONE]\n\n"
            finally:
                if not finalized:
                    finalized = True
                    await gateway_kernel.finalize_shielded(ctx, release_after=True)

        return StreamingResponse(
            _custom_sse_gen(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "X-OmniGate-Request-Id": ctx.request_id,
                "X-OmniGate-Protocol": protocol_name,
            },
        )

    try:
        content = await execute_non_stream_with_fallback(ctx)
        await plugin_manager.run_after_response(ctx)
        formatted = proto.format_response(
            request_id=ctx.request_id,
            model=ctx.logical_model,
            content=content,
            reasoning=ctx.response_reasoning or "",
            tool_calls=list(ctx.response_tool_calls or []),
            prompt_tokens=ctx.prompt_tokens,
            completion_tokens=ctx.completion_tokens,
            cost_cny=ctx.cost_cny,
            finish_reason=ctx.finish_reason or "stop",
        )
        return JSONResponse(content=formatted, headers={"X-OmniGate-Request-Id": ctx.request_id})
    except (PluginBlockError, UpstreamError) as exc:
        ctx.status_code = exc.status_code
        await plugin_manager.run_on_error(ctx, exc)
        await plugin_manager.run_after_response(ctx)
        return build_openai_error_response(
            status_code=exc.status_code,
            code=getattr(exc, "error_code", "protocol_dispatch_error"),
            message=exc.message,
            request_id=ctx.request_id,
            source="upstream" if isinstance(exc, UpstreamError) else "plugin",
        )
    finally:
        auth_quota_plugin.release_for_ctx(ctx)
