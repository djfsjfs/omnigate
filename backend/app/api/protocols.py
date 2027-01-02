from __future__ import annotations

import asyncio
import hashlib
import json
import math
import time
import uuid
from collections.abc import AsyncGenerator
from typing import Any

import httpx
from fastapi import APIRouter, Depends, Header, HTTPException, Request
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.core.adaptive_router import adaptive_router
from app.core.alerts import alert_dispatcher
from app.core.circuit_breaker import circuit_breakers
from app.core.errors import build_openai_error_response
from app.core.http_client import get_http_client
from app.core.plugin_engine import PluginBlockError, PluginContext, plugin_manager
from app.core.providers import breaker_key_for_api_key, provider_registry
from app.core.security import extract_client_ip, validate_upstream_base_url_async
from app.core.upstream import (
    UpstreamError,
    _parse_retry_after_header,
    estimate_tokens,
    execute_non_stream_with_fallback,
    execute_stream_with_fallback,
)
from app.db.database import AsyncSessionLocal, get_db
from app.plugins import auth_quota_plugin

router = APIRouter(tags=["protocols"])
_DETACHED_FINALIZE_TASKS: set[asyncio.Task[Any]] = set()


async def _run_stream_after_response(ctx: PluginContext, *, release_after: bool = False) -> None:
    """Run post-response plugins on a fresh AsyncSession outside FastAPI's closed Depends(get_db)."""
    try:
        async with AsyncSessionLocal() as stream_db:
            ctx.db = stream_db
            await plugin_manager.run_after_response(ctx)
    finally:
        if release_after:
            auth_quota_plugin.release_for_ctx(ctx)


def _extract_client_ip(request: Request) -> str:
    return extract_client_ip(request)


def _extract_app_key(x_api_key: str | None, authorization: str | None) -> str:
    if x_api_key and x_api_key.strip():
        return x_api_key.strip()
    if authorization:
        parts = authorization.strip().split(" ", 1)
        if len(parts) == 2 and parts[0].lower() == "bearer":
            return parts[1].strip()
        return authorization.strip()
    return ""


def _anthropic_error_type(status_code: int) -> str:
    return {
        400: "invalid_request_error",
        401: "authentication_error",
        402: "billing_error",
        403: "permission_error",
        404: "not_found_error",
        429: "rate_limit_error",
        503: "overloaded_error",
    }.get(status_code, "api_error")


def _anthropic_error_response(
    status_code: int,
    code: str,
    message: str,
    request_id: str,
    retry_after: int | None = None,
) -> JSONResponse:
    headers = {"X-OmniGate-Request-Id": request_id}
    if retry_after is not None:
        headers["Retry-After"] = str(retry_after)
    return JSONResponse(
        status_code=status_code,
        content={
            "type": "error",
            "error": {
                "type": _anthropic_error_type(status_code),
                "code": code,
                "message": message,
                "request_id": request_id,
            },
        },
        headers=headers,
    )


# ==================== ANTHROPIC /v1/messages ====================


class AnthropicMessageItem(BaseModel):
    model_config = ConfigDict(extra="allow")

    role: str
    content: str | list[dict[str, Any]]


class AnthropicMessagesRequest(BaseModel):
    model_config = ConfigDict(extra="allow")

    model: str
    messages: list[AnthropicMessageItem] = Field(min_length=1)
    max_tokens: int = Field(default=1024, ge=1, le=2_000_000)
    system: str | list[dict[str, Any]] | None = None
    temperature: float | None = Field(default=None, ge=0.0, le=2.0, allow_inf_nan=False)
    top_p: float | None = Field(default=None, ge=0.0, le=1.0, allow_inf_nan=False)
    stop_sequences: list[str] | None = None
    stream: bool = False
    tools: list[dict[str, Any]] | None = None
    tool_choice: dict[str, Any] | None = None
    thinking: dict[str, Any] | None = None


def _translate_anthropic_to_openai(req: AnthropicMessagesRequest) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    oai_messages: list[dict[str, Any]] = []

    if req.system:
        if isinstance(req.system, str):
            oai_messages.append({"role": "system", "content": req.system})
        elif isinstance(req.system, list):
            sys_text = "\n".join(
                str(b.get("text", "")) for b in req.system if isinstance(b, dict) and b.get("type") == "text"
            ).strip()
            if sys_text:
                oai_messages.append({"role": "system", "content": sys_text})

    for msg in req.messages:
        role = msg.role
        content = msg.content
        if isinstance(content, str):
            oai_messages.append({"role": role, "content": content})
            continue

        # Multimodal / Tool Use / Tool Result content block array
        text_or_media: list[dict[str, Any]] = []
        tool_calls: list[dict[str, Any]] = []
        tool_results: list[dict[str, Any]] = []

        for block in content:
            if not isinstance(block, dict):
                continue
            btype = block.get("type")
            if btype == "text":
                text_or_media.append({"type": "text", "text": str(block.get("text", ""))})
            elif btype == "image":
                src = block.get("source")
                if not isinstance(src, dict):
                    continue
                if src.get("type") == "base64":
                    media_type = src.get("media_type", "image/png")
                    data = src.get("data", "")
                    text_or_media.append({"type": "image_url", "image_url": {"url": f"data:{media_type};base64,{data}"}})
                elif src.get("url"):
                    text_or_media.append({"type": "image_url", "image_url": {"url": str(src["url"])}})
            elif btype == "tool_use":
                tool_calls.append(
                    {
                        "id": str(block.get("id") or f"toolu_{uuid.uuid4().hex[:12]}"),
                        "type": "function",
                        "function": {
                            "name": str(block.get("name") or ""),
                            "arguments": json.dumps(block.get("input") or {}, ensure_ascii=False),
                        },
                    }
                )
            elif btype == "tool_result":
                raw_res = block.get("content")
                is_err = bool(block.get("is_error"))
                if raw_res is None:
                    res_content: Any = ""
                elif isinstance(raw_res, list):
                    parts_out: list[dict[str, Any]] = []
                    has_media = False
                    for p in raw_res:
                        if not isinstance(p, dict):
                            continue
                        if p.get("type") == "text":
                            parts_out.append({"type": "text", "text": str(p.get("text") or "")})
                        elif p.get("type") == "image":
                            src = p.get("source")
                            if not isinstance(src, dict):
                                continue
                            if src.get("type") == "base64":
                                media_type = src.get("media_type", "image/png")
                                data = src.get("data", "")
                                parts_out.append(
                                    {"type": "image_url", "image_url": {"url": f"data:{media_type};base64,{data}"}}
                                )
                                has_media = True
                            elif src.get("url"):
                                parts_out.append({"type": "image_url", "image_url": {"url": str(src["url"])}})
                                has_media = True
                    if has_media:
                        if is_err:
                            parts_out.insert(0, {"type": "text", "text": "[Tool Error]"})
                        res_content = parts_out
                    else:
                        joined = "\n".join(str(p.get("text") or "") for p in parts_out)
                        res_content = f"[Tool Error] {joined}" if is_err else joined
                else:
                    s_res = str(raw_res)
                    res_content = f"[Tool Error] {s_res}" if is_err else s_res
                tool_results.append(
                    {
                        "role": "tool",
                        "tool_call_id": str(block.get("tool_use_id") or ""),
                        "content": res_content,
                    }
                )

        if tool_results:
            oai_messages.extend(tool_results)
        if text_or_media or tool_calls:
            all_text = all(isinstance(p, dict) and p.get("type") == "text" for p in text_or_media)
            if role == "assistant" or (all_text and text_or_media):
                joined_text = "\n".join(
                    str(p.get("text", "")) for p in text_or_media if isinstance(p, dict) and p.get("type") == "text"
                )
                entry: dict[str, Any] = {
                    "role": role,
                    "content": joined_text if joined_text else (None if tool_calls else ""),
                }
                if tool_calls:
                    entry["tool_calls"] = tool_calls
                oai_messages.append(entry)
            else:
                entry = {
                    "role": role,
                    "content": text_or_media if text_or_media else None,
                }
                if tool_calls:
                    entry["tool_calls"] = tool_calls
                oai_messages.append(entry)

    extra_params: dict[str, Any] = {}
    if req.top_p is not None:
        extra_params["top_p"] = req.top_p
    if req.stop_sequences:
        extra_params["stop"] = req.stop_sequences
    if req.thinking:
        # BB1: Mark Anthropic-origin thinking intent so upstream.py translates per adapter_type without leaking to strict OpenAI upstreams
        extra_params["_anthropic_thinking"] = req.thinking
        extra_params["_thinking_from_anthropic"] = True
        if str(req.thinking.get("type") or "").strip().lower() in {"enabled", "adaptive"}:
            extra_params["enable_thinking"] = True
    if req.tools:
        oai_tools = []
        for t in req.tools:
            oai_tools.append(
                {
                    "type": "function",
                    "function": {
                        "name": t.get("name", ""),
                        "description": t.get("description", ""),
                        "parameters": t.get("input_schema") or {"type": "object", "properties": {}},
                    },
                }
            )
        extra_params["tools"] = oai_tools
    if isinstance(req.tool_choice, dict):
        tc_type = req.tool_choice.get("type")
        if tc_type == "auto":
            extra_params["tool_choice"] = "auto"
        elif tc_type == "any":
            extra_params["tool_choice"] = "required"
        elif tc_type == "none":
            extra_params["tool_choice"] = "none"
        elif tc_type == "tool" and req.tool_choice.get("name"):
            extra_params["tool_choice"] = {"type": "function", "function": {"name": req.tool_choice["name"]}}

    return oai_messages, extra_params


def _map_stop_reason(finish_reason: str | None) -> str:
    if finish_reason == "tool_calls":
        return "tool_use"
    if finish_reason == "length":
        return "max_tokens"
    return "end_turn"


def _build_anthropic_content_blocks(ctx: PluginContext, content_text: str) -> list[dict[str, Any]]:
    blocks: list[dict[str, Any]] = []
    if ctx.response_reasoning:
        blocks.append({"type": "thinking", "thinking": ctx.response_reasoning})
    if content_text:
        blocks.append({"type": "text", "text": content_text})
    for idx, tc in enumerate(ctx.response_tool_calls or []):
        fn = tc.get("function") or {}
        raw_args = fn.get("arguments", "{}")
        if isinstance(raw_args, str):
            stripped = raw_args.strip()
            if not stripped:
                parsed_input: dict[str, Any] = {}
            else:
                try:
                    loaded = json.loads(stripped)
                    if isinstance(loaded, dict):
                        parsed_input = loaded
                    elif loaded is None:
                        parsed_input = {}
                    else:
                        parsed_input = {"value": loaded}
                except json.JSONDecodeError:
                    parsed_input = {"raw": raw_args}
        elif isinstance(raw_args, dict):
            parsed_input = raw_args
        elif raw_args is None:
            parsed_input = {}
        else:
            parsed_input = {"value": raw_args}
        blocks.append(
            {
                "type": "tool_use",
                "id": tc.get("id") or f"toolu_{ctx.request_id}_{idx}",
                "name": fn.get("name") or "tool",
                "input": parsed_input,
            }
        )
    if not blocks:
        blocks.append({"type": "text", "text": ""})
    return blocks


@router.post("/v1/messages")
async def anthropic_messages(
    req: AnthropicMessagesRequest,
    request: Request,
    x_api_key: str | None = Header(default=None, alias="x-api-key"),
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
    """Anthropic Messages API 兼容入口（支持 Claude Code / Anthropic SDK 直接对接 OmniGate 任意上游模型）"""
    api_key = _extract_app_key(x_api_key, authorization)
    oai_messages, extra_params = _translate_anthropic_to_openai(req)
    if not oai_messages:
        return _anthropic_error_response(
            400,
            "invalid_request_error",
            "messages 翻译后不能为空，请提供有效的文本、图片或工具调用内容",
            f"req_{int(time.time() * 1000)}",
        )
    if x_omnigate_allowed_regions and x_omnigate_allowed_regions.strip():
        extra_params["_allowed_regions"] = x_omnigate_allowed_regions.strip()
    raw_tags = [t.strip() for t in (x_omnigate_tags or "").split(",") if t.strip()]
    if x_omnigate_project and x_omnigate_project.strip():
        proj_tag = f"project:{x_omnigate_project.strip()}"
        if proj_tag not in raw_tags:
            raw_tags.insert(0, proj_tag)

    allow_sim = settings.omnigate_debug or not settings.omnigate_admin_auth_enabled
    ctx = PluginContext(
        api_key=api_key,
        logical_model=req.model,
        messages=oai_messages,
        stream=req.stream,
        temperature=req.temperature,
        max_tokens=req.max_tokens,
        extra_params=extra_params,
        simulate_429=allow_sim and ((x_simulate_429 or "").lower() in {"1", "true", "yes"}),
        client_ip=_extract_client_ip(request),
        caller_user=(x_omnigate_user or "").strip(),
        caller_trace_id=(x_omnigate_trace_id or traceparent or "").strip(),
        cost_tags=",".join(raw_tags)[:255],
        db=db,
    )
    ctx.add_tag("anthropic")

    try:
        await plugin_manager.run_before_request(ctx)
    except PluginBlockError as exc:
        try:
            await plugin_manager.run_after_response(ctx)
        except PluginBlockError:
            pass
        finally:
            auth_quota_plugin.release_for_ctx(ctx)
        retry_after = 60 if exc.status_code == 429 else (30 if exc.status_code == 503 else None)
        return _anthropic_error_response(exc.status_code, exc.error_code, exc.message, ctx.request_id, retry_after)
    except BaseException:
        auth_quota_plugin.release_for_ctx(ctx)
        raise

    msg_id = f"msg_{ctx.request_id.replace('req_', '')}"

    if req.stream:
        async def anthropic_sse() -> AsyncGenerator[str, None]:
            def _ev(name: str, payload: dict[str, Any]) -> str:
                return f"event: {name}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"

            est_prompt_toks = sum(estimate_tokens(m.get("content")) for m in ctx.messages) + 8
            message_started = False

            def _ensure_message_start() -> str:
                nonlocal message_started
                if message_started:
                    return ""
                message_started = True
                return _ev(
                    "message_start",
                    {
                        "type": "message_start",
                        "message": {
                            "id": msg_id,
                            "type": "message",
                            "role": "assistant",
                            "model": ctx.logical_model,
                            "content": [],
                            "stop_reason": None,
                            "stop_sequence": None,
                            "usage": {"input_tokens": ctx.prompt_tokens or est_prompt_toks, "output_tokens": 0},
                        },
                    },
                )

            block_index = 0
            open_block_type: str | None = None
            open_tool_upstream_idx: int | None = None

            buffered_tools: dict[int, dict[str, Any]] = {}
            buffered_tool_order: list[int] = []

            def _close_open_block() -> str:
                nonlocal open_block_type, open_tool_upstream_idx, block_index
                if open_block_type is None:
                    return ""
                ev = _ev("content_block_stop", {"type": "content_block_stop", "index": block_index})
                block_index += 1
                open_block_type = None
                open_tool_upstream_idx = None
                return ev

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
                    start_ev = _ensure_message_start()
                    if start_ev:
                        yield start_ev

                    if delta.reasoning_content:
                        if open_block_type != "thinking":
                            closed = _close_open_block()
                            if closed:
                                yield closed
                            open_block_type = "thinking"
                            yield _ev(
                                "content_block_start",
                                {
                                    "type": "content_block_start",
                                    "index": block_index,
                                    "content_block": {"type": "thinking", "thinking": ""},
                                },
                            )
                        yield _ev(
                            "content_block_delta",
                            {
                                "type": "content_block_delta",
                                "index": block_index,
                                "delta": {"type": "thinking_delta", "thinking": delta.reasoning_content},
                            },
                        )

                    if delta.content:
                        if open_block_type != "text":
                            closed = _close_open_block()
                            if closed:
                                yield closed
                            open_block_type = "text"
                            yield _ev(
                                "content_block_start",
                                {
                                    "type": "content_block_start",
                                    "index": block_index,
                                    "content_block": {"type": "text", "text": ""},
                                },
                            )
                        yield _ev(
                            "content_block_delta",
                            {
                                "type": "content_block_delta",
                                "index": block_index,
                                "delta": {"type": "text_delta", "text": delta.content},
                            },
                        )

                    if delta.tool_calls:
                        for pos, tc in enumerate(delta.tool_calls):
                            if not isinstance(tc, dict):
                                continue
                            fn = tc.get("function") or {}
                            raw_idx = tc.get("index")
                            try:
                                tc_idx = int(raw_idx) if raw_idx is not None else pos
                            except (TypeError, ValueError):
                                tc_idx = pos
                            entry = buffered_tools.get(tc_idx)
                            if entry is None:
                                entry = {"id": "", "name": "", "args": []}
                                buffered_tools[tc_idx] = entry
                                buffered_tool_order.append(tc_idx)
                            if tc.get("id"):
                                entry["id"] = str(tc["id"])
                            if fn.get("name"):
                                entry["name"] += str(fn["name"])
                            args_str = fn.get("arguments")
                            if isinstance(args_str, str) and args_str:
                                entry["args"].append(args_str)

                start_ev = _ensure_message_start()
                if start_ev:
                    yield start_ev

                closed = _close_open_block()
                if closed:
                    yield closed

                if "output_blocked" in ctx.tags:
                    buffered_tool_order.clear()
                    buffered_tools.clear()

                for tc_idx in buffered_tool_order:
                    entry = buffered_tools[tc_idx]
                    tool_block_idx = block_index
                    block_index += 1
                    yield _ev(
                        "content_block_start",
                        {
                            "type": "content_block_start",
                            "index": tool_block_idx,
                            "content_block": {
                                "type": "tool_use",
                                "id": entry["id"] or f"toolu_{tool_block_idx}",
                                "name": entry["name"] or "tool",
                                "input": {},
                            },
                        },
                    )
                    for args_piece in entry["args"]:
                        yield _ev(
                            "content_block_delta",
                            {
                                "type": "content_block_delta",
                                "index": tool_block_idx,
                                "delta": {"type": "input_json_delta", "partial_json": args_piece},
                            },
                        )
                    yield _ev("content_block_stop", {"type": "content_block_stop", "index": tool_block_idx})

                stream_stop_reason = "tool_use" if buffered_tool_order else _map_stop_reason(ctx.finish_reason)
                yield _ev(
                    "message_delta",
                    {
                        "type": "message_delta",
                        "delta": {"stop_reason": stream_stop_reason, "stop_sequence": None},
                        "usage": {
                            "input_tokens": max(
                                0,
                                (ctx.prompt_tokens or est_prompt_toks)
                                - int(ctx.cached_tokens or 0)
                                - int(ctx.cache_write_tokens or 0),
                            ),
                            "output_tokens": ctx.completion_tokens,
                            "cache_read_input_tokens": ctx.cached_tokens,
                            "cache_creation_input_tokens": ctx.cache_write_tokens,
                        },
                    },
                )
                # Commit billing & audit BEFORE sending message_stop so clients closing on
                # message_stop cannot cancel DB persistence.
                await _finalize_once()
                yield _ev("message_stop", {"type": "message_stop"})
            except PluginBlockError as exc:
                ctx.status_code = exc.status_code
                await _finalize_once()
                yield _ev(
                    "error",
                    {
                        "type": "error",
                        "error": {
                            "type": _anthropic_error_type(exc.status_code),
                            "code": exc.error_code,
                            "message": exc.message,
                        },
                    },
                )
            except UpstreamError as exc:
                ctx.status_code = exc.status_code
                await _finalize_once()
                yield _ev(
                    "error",
                    {
                        "type": "error",
                        "error": {"type": _anthropic_error_type(exc.status_code), "message": exc.message},
                    },
                )
            except (asyncio.CancelledError, GeneratorExit):
                if not after_done and ctx.status_code == 200:
                    ctx.status_code = 499
                    ctx.add_tag("client_disconnected")
                raise
            except Exception as exc:
                ctx.status_code = 500
                ctx.add_tag("internal_error")
                await _finalize_once()
                yield _ev(
                    "error",
                    {
                        "type": "error",
                        "error": {"type": "api_error", "message": str(exc) or "流式响应发生内部异常"},
                    },
                )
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
            anthropic_sse(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "X-OmniGate-Request-Id": ctx.request_id,
                "X-OmniGate-Protocol": "anthropic",
            },
        )

    try:
        try:
            content = await execute_non_stream_with_fallback(ctx)
        except PluginBlockError as exc:
            ctx.status_code = exc.status_code
            try:
                await plugin_manager.run_after_response(ctx)
            except PluginBlockError:
                pass
            return _anthropic_error_response(exc.status_code, exc.error_code, exc.message, ctx.request_id)
        except UpstreamError as exc:
            ctx.status_code = exc.status_code
            try:
                await plugin_manager.run_after_response(ctx)
            except PluginBlockError:
                pass
            retry_after = (
                int(exc.retry_after_sec)
                if getattr(exc, "retry_after_sec", None)
                else (60 if exc.status_code == 429 else (30 if exc.status_code == 503 else None))
            )
            return _anthropic_error_response(exc.status_code, "upstream_error", exc.message, ctx.request_id, retry_after)

        try:
            await plugin_manager.run_after_response(ctx)
        except PluginBlockError as exc:
            return _anthropic_error_response(exc.status_code, exc.error_code, exc.message, ctx.request_id)
    finally:
        auth_quota_plugin.release_for_ctx(ctx)
    final_content = ctx.response_text if ctx.output_guard_hit else content
    final_stop_reason = (
        "tool_use"
        if ctx.response_tool_calls
        else ("max_tokens" if ctx.finish_reason == "length" else "end_turn")
    )
    return JSONResponse(
        content={
            "id": msg_id,
            "type": "message",
            "role": "assistant",
            "model": ctx.logical_model,
            "content": _build_anthropic_content_blocks(ctx, final_content),
            "stop_reason": final_stop_reason,
            "stop_sequence": None,
            "usage": {
                "input_tokens": max(0, ctx.prompt_tokens - int(ctx.cached_tokens or 0) - int(ctx.cache_write_tokens or 0)),
                "output_tokens": ctx.completion_tokens,
                "cache_read_input_tokens": ctx.cached_tokens,
                "cache_creation_input_tokens": ctx.cache_write_tokens,
            },
        },
        headers={
            "X-OmniGate-Request-Id": ctx.request_id,
            "X-OmniGate-Protocol": "anthropic",
            "X-OmniGate-Cache": "HIT" if ctx.cache_hit else "MISS",
        },
    )


# ==================== OPENAI /v1/embeddings ====================


class EmbeddingRequest(BaseModel):
    model_config = ConfigDict(extra="allow")

    model: str
    input: str | list[str]
    encoding_format: str | None = "float"
    dimensions: int | None = None


def _mock_embedding_vector(text: str, dims: int = 64) -> list[float]:
    dims = max(8, min(1536, dims))
    raw: list[float] = []
    seed = text.encode("utf-8")
    counter = 0
    while len(raw) < dims:
        digest = hashlib.sha256(seed + counter.to_bytes(4, "big")).digest()
        for i in range(0, len(digest), 2):
            if len(raw) >= dims:
                break
            val = int.from_bytes(digest[i : i + 2], "big") / 32767.5 - 1.0
            raw.append(val)
        counter += 1
    norm = math.sqrt(sum(v * v for v in raw)) or 1.0
    return [round(v / norm, 6) for v in raw]


@router.post("/v1/embeddings")
async def create_embeddings(
    req: EmbeddingRequest,
    request: Request,
    authorization: str | None = Header(default=None),
    x_omnigate_user: str | None = Header(default=None, alias="X-OmniGate-User"),
    x_omnigate_trace_id: str | None = Header(default=None, alias="X-OmniGate-Trace-Id"),
    x_omnigate_tags: str | None = Header(default=None, alias="X-OmniGate-Tags"),
    x_omnigate_project: str | None = Header(default=None, alias="X-OmniGate-Project"),
    x_omnigate_allowed_regions: str | None = Header(default=None, alias="X-OmniGate-Allowed-Regions"),
    traceparent: str | None = Header(default=None, alias="traceparent"),
    db: AsyncSession = Depends(get_db),
):
    """OpenAI 兼容向量嵌入统一入口（复用完整鉴权、模型授权、限流、路由兜底与计费审计管线）"""
    api_key = _extract_app_key(None, authorization)
    inputs = [req.input] if isinstance(req.input, str) else list(req.input)
    if not inputs:
        return build_openai_error_response(
            status_code=400,
            code="invalid_request",
            message="input 不能为空",
            source="gateway",
        )

    raw_tags = [t.strip() for t in (x_omnigate_tags or "").split(",") if t.strip()]
    if x_omnigate_project and x_omnigate_project.strip():
        proj_tag = f"project:{x_omnigate_project.strip()}"
        if proj_tag not in raw_tags:
            raw_tags.insert(0, proj_tag)

    emb_extra: dict[str, Any] = {
        "_skip_response_cache": True,
        "_skip_prompt_inject": True,
        "_skip_context_guard": True,
        "_skip_quality_eval": True,
        "_skip_shadow": True,
    }
    if x_omnigate_allowed_regions and x_omnigate_allowed_regions.strip():
        emb_extra["_allowed_regions"] = x_omnigate_allowed_regions.strip()

    ctx = PluginContext(
        api_key=api_key,
        logical_model=req.model,
        messages=[{"role": "user", "content": txt} for txt in inputs],
        stream=False,
        extra_params=emb_extra,
        client_ip=_extract_client_ip(request),
        caller_user=(x_omnigate_user or "").strip(),
        caller_trace_id=(x_omnigate_trace_id or traceparent or "").strip(),
        cost_tags=",".join(raw_tags)[:255],
        db=db,
    )
    ctx.add_tag("embeddings")

    try:
        await plugin_manager.run_before_request(ctx)
    except PluginBlockError as exc:
        try:
            await plugin_manager.run_after_response(ctx)
        except PluginBlockError:
            pass
        finally:
            auth_quota_plugin.release_for_ctx(ctx)
        retry_after = 60 if exc.status_code == 429 else (30 if exc.status_code == 503 else None)
        return build_openai_error_response(
            status_code=exc.status_code,
            code=exc.error_code,
            message=exc.message,
            request_id=ctx.request_id,
            source="gateway",
            retry_after=retry_after,
        )
    except BaseException:
        auth_quota_plugin.release_for_ctx(ctx)
        raise

    # Use PII-masked user texts from ctx.messages so system prompts never leak into embeddings
    sanitized_inputs = [str(m.get("content") or "") for m in ctx.messages if m.get("role") == "user"] or inputs
    candidates = ctx.route_candidates or ([ctx.selected_candidate] if ctx.selected_candidate else [])
    last_err: Exception | None = None
    result_body: dict[str, Any] | None = None

    try:
        for idx, cand in enumerate(candidates):
            ctx.selected_candidate = cand
            prov = cand.provider
            adapter = provider_registry.get(prov.adapter_type)
            bk = breaker_key_for_api_key(prov.name, cand.key_label)
            avail, probe_token = circuit_breakers.acquire_slot(bk, probe_timeout_sec=prov.timeout_sec)
            if not avail:
                if idx + 1 < len(candidates):
                    ctx.fallback_triggered = True
                    ctx.add_tag("fallback")
                    continue
                ctx.status_code = 503
                try:
                    await plugin_manager.run_after_response(ctx)
                except PluginBlockError:
                    pass
                return build_openai_error_response(
                    status_code=503,
                    code="circuit_open",
                    message=f"候选 Key 处于熔断或半开探活占用中：{cand.display_target}",
                    request_id=ctx.request_id,
                    source="gateway",
                    retry_after=30,
                )
            t0 = time.monotonic()
            probe_resolved = probe_token is None

            try:
                if adapter.is_mock_mode(prov):
                    dims = req.dimensions or 64
                    vectors = [
                        {"object": "embedding", "index": i, "embedding": _mock_embedding_vector(txt, dims)}
                        for i, txt in enumerate(sanitized_inputs)
                    ]
                    prompt_toks = sum(estimate_tokens(t) for t in sanitized_inputs)
                    ctx.ttft_ms = max(1, int((time.monotonic() - t0) * 1000))
                    ctx.prompt_tokens = prompt_toks
                    ctx.completion_tokens = 0
                    circuit_breakers.record_success(bk)
                    probe_resolved = True
                    result_body = {
                        "object": "list",
                        "data": vectors,
                        "model": ctx.logical_model,
                        "usage": {"prompt_tokens": prompt_toks, "total_tokens": prompt_toks},
                    }
                    break

                url = adapter.resolve_endpoint(
                    prov,
                    "embeddings",
                    cand.provider_model.upstream_model,
                    model_override=getattr(cand.provider_model, "upstream_endpoint_override", "") or "",
                )
                try:
                    await validate_upstream_base_url_async(url, prov.adapter_type)
                except HTTPException as exc:
                    raise UpstreamError(403, str(exc.detail), cand.display_target, non_retryable=True) from exc
                headers = adapter.build_headers(prov, cand.api_key_secret)
                payload: dict[str, Any] = {
                    "model": cand.provider_model.upstream_model,
                    "input": sanitized_inputs[0] if isinstance(req.input, str) else sanitized_inputs,
                }
                if req.dimensions:
                    payload["dimensions"] = req.dimensions
                if req.encoding_format:
                    payload["encoding_format"] = req.encoding_format

                client = get_http_client()
                resp = await client.post(url, headers=headers, json=payload, timeout=httpx.Timeout(prov.timeout_sec))
                if resp.status_code >= 400:
                    retry_after_sec = (
                        _parse_retry_after_header(resp.headers.get("retry-after"))
                        if resp.status_code in {429, 503}
                        else None
                    )
                    raise UpstreamError(
                        resp.status_code,
                        resp.text[:300],
                        cand.display_target,
                        retry_after_sec=retry_after_sec,
                    )

                data = resp.json()
                if not isinstance(data, dict):
                    raise UpstreamError(502, "上游 Embeddings 返回非对象 JSON 响应", cand.display_target)
                if data.get("error"):
                    err_obj = data["error"]
                    err_msg = err_obj.get("message", str(err_obj)) if isinstance(err_obj, dict) else str(err_obj)
                    raise UpstreamError(502, f"上游返回业务错误: {err_msg[:300]}", cand.display_target)
                if not isinstance(data.get("data"), list):
                    raise UpstreamError(502, "上游 Embeddings 响应缺少有效 data 向量数组", cand.display_target)
                usage = data.get("usage") or {}
                ctx.ttft_ms = max(1, int((time.monotonic() - t0) * 1000))
                ctx.prompt_tokens = int(usage.get("prompt_tokens") or sum(estimate_tokens(t) for t in sanitized_inputs))
                ctx.completion_tokens = 0
                circuit_breakers.record_success(bk)
                probe_resolved = True
                data["model"] = ctx.logical_model
                result_body = data
                break
            except Exception as exc:
                last_err = exc
                elapsed_ms = (time.monotonic() - t0) * 1000
                non_retryable = isinstance(exc, UpstreamError) and (
                    exc.non_retryable or exc.status_code in {400, 404, 413, 415, 422}
                )
                if non_retryable:
                    if not probe_resolved and probe_token is not None:
                        circuit_breakers.release_probe(bk, probe_token)
                    probe_resolved = True
                else:
                    adaptive_router.record_outcome(
                        cand.provider_model.id,
                        elapsed_ms,
                        False,
                        label=f"{prov.name}/{cand.provider_model.model_name}",
                    )
                    retry_after_sec = getattr(exc, "retry_after_sec", None)
                    state = circuit_breakers.record_failure(bk, retry_after_sec=retry_after_sec)
                    probe_resolved = True
                    if retry_after_sec:
                        ctx.add_tag("retry_after_cooldown")
                    if state == "OPEN":
                        alert_dispatcher.fire_and_forget(
                            event="circuit_open",
                            dedupe_key=bk,
                            severity="critical",
                            title=f"上游 API Key 触发熔断：{cand.display_target}",
                            detail=f"Embeddings 最近错误：{exc}",
                        )
                    if idx + 1 < len(candidates):
                        ctx.fallback_triggered = True
                        ctx.add_tag("fallback")
                        continue
                ctx.status_code = exc.status_code if isinstance(exc, UpstreamError) else 502
                await plugin_manager.run_on_error(ctx, exc)
                try:
                    await plugin_manager.run_after_response(ctx)
                except PluginBlockError:
                    pass
                retry_hdr = (
                    int(getattr(exc, "retry_after_sec", None) or 10)
                    if ctx.status_code in {429, 502, 503, 504}
                    else None
                )
                return build_openai_error_response(
                    status_code=ctx.status_code,
                    code="upstream_error",
                    message=f"Embeddings 上游调用失败: {last_err}",
                    request_id=ctx.request_id,
                    source="upstream",
                    retry_after=retry_hdr,
                )
            finally:
                if not probe_resolved and probe_token is not None:
                    circuit_breakers.release_probe(bk, probe_token)

        if result_body is not None:
            try:
                await plugin_manager.run_after_response(ctx)
            except PluginBlockError as exc:
                retry_after = 60 if exc.status_code == 429 else (30 if exc.status_code == 503 else None)
                return build_openai_error_response(
                    status_code=exc.status_code,
                    code=exc.error_code,
                    message=exc.message,
                    request_id=ctx.request_id,
                    source="gateway",
                    retry_after=retry_after,
                )
            return JSONResponse(content=result_body, headers={"X-OmniGate-Request-Id": ctx.request_id})

        ctx.status_code = 503
        try:
            await plugin_manager.run_after_response(ctx)
        except PluginBlockError:
            pass
        return build_openai_error_response(
            status_code=503,
            code="no_available_channel",
            message="无可用模型通道",
            request_id=ctx.request_id,
            source="gateway",
            retry_after=30,
        )
    finally:
        auth_quota_plugin.release_for_ctx(ctx)
