from __future__ import annotations

import hashlib
import json
import math
import time
from collections.abc import AsyncGenerator
from typing import Any

import httpx
from fastapi import APIRouter, Depends, Header, Request
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.circuit_breaker import circuit_breakers
from app.core.http_client import get_http_client
from app.core.plugin_engine import PluginBlockError, PluginContext, plugin_manager
from app.core.providers import breaker_key_for_api_key, provider_registry
from app.core.upstream import (
    UpstreamError,
    estimate_tokens,
    execute_non_stream_with_fallback,
    execute_stream_with_fallback,
)
from app.db.database import get_db
from app.plugins import auth_quota_plugin

router = APIRouter(tags=["protocols"])


def _extract_client_ip(request: Request) -> str:
    xff = request.headers.get("x-forwarded-for") or ""
    if xff:
        return xff.split(",")[0].strip()
    return request.client.host if request.client else ""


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
    max_tokens: int = 1024
    system: str | list[dict[str, Any]] | None = None
    temperature: float | None = None
    top_p: float | None = None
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
                src = block.get("source") or {}
                if src.get("type") == "base64":
                    media_type = src.get("media_type", "image/png")
                    data = src.get("data", "")
                    text_or_media.append({"type": "image_url", "image_url": {"url": f"data:{media_type};base64,{data}"}})
                elif src.get("url"):
                    text_or_media.append({"type": "image_url", "image_url": {"url": str(src["url"])}})
            elif btype == "tool_use":
                tool_calls.append(
                    {
                        "id": str(block.get("id") or f"toolu_{int(time.time() * 1000)}"),
                        "type": "function",
                        "function": {
                            "name": str(block.get("name") or ""),
                            "arguments": json.dumps(block.get("input") or {}, ensure_ascii=False),
                        },
                    }
                )
            elif btype == "tool_result":
                raw_res = block.get("content", "")
                if isinstance(raw_res, list):
                    res_text = "\n".join(
                        str(p.get("text", "")) for p in raw_res if isinstance(p, dict) and p.get("type") == "text"
                    )
                else:
                    res_text = str(raw_res)
                tool_results.append(
                    {
                        "role": "tool",
                        "tool_call_id": str(block.get("tool_use_id") or ""),
                        "content": res_text,
                    }
                )

        if tool_results:
            oai_messages.extend(tool_results)
        if text_or_media or tool_calls:
            if len(text_or_media) == 1 and text_or_media[0]["type"] == "text" and not tool_calls:
                oai_messages.append({"role": role, "content": text_or_media[0]["text"]})
            else:
                entry: dict[str, Any] = {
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
        extra_params["thinking"] = req.thinking
        if req.thinking.get("type") == "enabled":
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
    for tc in ctx.response_tool_calls or []:
        fn = tc.get("function") or {}
        raw_args = fn.get("arguments", "{}")
        try:
            parsed_input = json.loads(raw_args) if isinstance(raw_args, str) else (raw_args or {})
        except json.JSONDecodeError:
            parsed_input = {"raw": raw_args}
        blocks.append(
            {
                "type": "tool_use",
                "id": tc.get("id") or f"toolu_{ctx.request_id}",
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
    db: AsyncSession = Depends(get_db),
):
    """Anthropic Messages API 兼容入口（支持 Claude Code / Anthropic SDK 直接对接 OmniGate 任意上游模型）"""
    api_key = _extract_app_key(x_api_key, authorization)
    oai_messages, extra_params = _translate_anthropic_to_openai(req)

    ctx = PluginContext(
        api_key=api_key,
        logical_model=req.model,
        messages=oai_messages,
        stream=req.stream,
        temperature=req.temperature,
        max_tokens=req.max_tokens,
        extra_params=extra_params,
        simulate_429=(x_simulate_429 or "").lower() in {"1", "true", "yes"},
        client_ip=_extract_client_ip(request),
        caller_user=(x_omnigate_user or "").strip(),
        caller_trace_id=(x_omnigate_trace_id or "").strip(),
        db=db,
    )
    ctx.add_tag("anthropic")

    try:
        await plugin_manager.run_before_request(ctx)
    except PluginBlockError as exc:
        try:
            await plugin_manager.run_after_response(ctx)
        finally:
            auth_quota_plugin.release_for_ctx(ctx)
        retry_after = 60 if exc.status_code == 429 else (30 if exc.status_code == 503 else None)
        return _anthropic_error_response(exc.status_code, exc.error_code, exc.message, ctx.request_id, retry_after)

    msg_id = f"msg_{ctx.request_id.replace('req_', '')}"

    if req.stream:
        async def anthropic_sse() -> AsyncGenerator[str, None]:
            def _ev(name: str, payload: dict[str, Any]) -> str:
                return f"event: {name}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"

            yield _ev(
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
                        "usage": {"input_tokens": ctx.prompt_tokens, "output_tokens": 0},
                    },
                },
            )

            block_index = 0
            open_block_type: str | None = None

            def _close_open_block() -> str:
                nonlocal open_block_type, block_index
                if open_block_type is None:
                    return ""
                ev = _ev("content_block_stop", {"type": "content_block_stop", "index": block_index})
                block_index += 1
                open_block_type = None
                return ev

            try:
                async for delta in execute_stream_with_fallback(ctx):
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
                        closed = _close_open_block()
                        if closed:
                            yield closed
                        for tc in delta.tool_calls:
                            fn = tc.get("function") or {}
                            yield _ev(
                                "content_block_start",
                                {
                                    "type": "content_block_start",
                                    "index": block_index,
                                    "content_block": {
                                        "type": "tool_use",
                                        "id": tc.get("id") or f"toolu_{block_index}",
                                        "name": fn.get("name") or "tool",
                                        "input": {},
                                    },
                                },
                            )
                            args_str = fn.get("arguments") or "{}"
                            if args_str:
                                yield _ev(
                                    "content_block_delta",
                                    {
                                        "type": "content_block_delta",
                                        "index": block_index,
                                        "delta": {"type": "input_json_delta", "partial_json": args_str},
                                    },
                                )
                            yield _ev("content_block_stop", {"type": "content_block_stop", "index": block_index})
                            block_index += 1

                closed = _close_open_block()
                if closed:
                    yield closed

                yield _ev(
                    "message_delta",
                    {
                        "type": "message_delta",
                        "delta": {"stop_reason": _map_stop_reason(ctx.finish_reason), "stop_sequence": None},
                        "usage": {"output_tokens": ctx.completion_tokens},
                    },
                )
                yield _ev("message_stop", {"type": "message_stop"})
            except UpstreamError as exc:
                ctx.status_code = exc.status_code
                yield _ev(
                    "error",
                    {
                        "type": "error",
                        "error": {"type": _anthropic_error_type(exc.status_code), "message": exc.message},
                    },
                )
            finally:
                try:
                    await plugin_manager.run_after_response(ctx)
                finally:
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
        content = await execute_non_stream_with_fallback(ctx)
    except UpstreamError as exc:
        ctx.status_code = exc.status_code
        await plugin_manager.run_after_response(ctx)
        return _anthropic_error_response(exc.status_code, "upstream_error", exc.message, ctx.request_id)

    await plugin_manager.run_after_response(ctx)
    return JSONResponse(
        content={
            "id": msg_id,
            "type": "message",
            "role": "assistant",
            "model": ctx.logical_model,
            "content": _build_anthropic_content_blocks(ctx, content),
            "stop_reason": _map_stop_reason(ctx.finish_reason),
            "stop_sequence": None,
            "usage": {
                "input_tokens": ctx.prompt_tokens,
                "output_tokens": ctx.completion_tokens,
                "cache_read_input_tokens": ctx.cached_tokens,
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
    db: AsyncSession = Depends(get_db),
):
    """OpenAI 兼容向量嵌入统一入口（复用完整鉴权、模型授权、限流、路由兜底与计费审计管线）"""
    api_key = _extract_app_key(None, authorization)
    inputs = [req.input] if isinstance(req.input, str) else list(req.input)
    if not inputs:
        return JSONResponse(status_code=400, content={"error": {"message": "input 不能为空", "type": "invalid_request_error"}})

    ctx = PluginContext(
        api_key=api_key,
        logical_model=req.model,
        messages=[{"role": "user", "content": "\n".join(inputs)}],
        stream=False,
        client_ip=_extract_client_ip(request),
        caller_user=(x_omnigate_user or "").strip(),
        caller_trace_id=(x_omnigate_trace_id or "").strip(),
        db=db,
    )
    ctx.add_tag("embeddings")

    try:
        await plugin_manager.run_before_request(ctx)
    except PluginBlockError as exc:
        await plugin_manager.run_after_response(ctx)
        return JSONResponse(
            status_code=exc.status_code,
            content={"error": {"message": exc.message, "code": exc.error_code, "type": "gateway_error"}},
            headers={"X-OmniGate-Request-Id": ctx.request_id},
        )

    candidates = ctx.route_candidates or ([ctx.selected_candidate] if ctx.selected_candidate else [])
    last_err: Exception | None = None

    for idx, cand in enumerate(candidates):
        ctx.selected_candidate = cand
        prov = cand.provider
        adapter = provider_registry.get(prov.adapter_type)
        bk = breaker_key_for_api_key(prov.name, cand.key_label)
        t0 = time.monotonic()

        try:
            if adapter.is_mock_mode(prov):
                dims = req.dimensions or 64
                vectors = [
                    {"object": "embedding", "index": i, "embedding": _mock_embedding_vector(txt, dims)}
                    for i, txt in enumerate(inputs)
                ]
                prompt_toks = sum(estimate_tokens(t) for t in inputs)
                ctx.ttft_ms = max(1, int((time.monotonic() - t0) * 1000))
                ctx.prompt_tokens = prompt_toks
                ctx.completion_tokens = 0
                circuit_breakers.record_success(bk)
                await plugin_manager.run_after_response(ctx)
                return JSONResponse(
                    content={
                        "object": "list",
                        "data": vectors,
                        "model": ctx.logical_model,
                        "usage": {"prompt_tokens": prompt_toks, "total_tokens": prompt_toks},
                    },
                    headers={"X-OmniGate-Request-Id": ctx.request_id},
                )

            url = prov.base_url.rstrip("/") + "/embeddings"
            headers = adapter.build_headers(prov, cand.api_key_secret)
            payload: dict[str, Any] = {"model": cand.provider_model.upstream_model, "input": inputs}
            if req.dimensions:
                payload["dimensions"] = req.dimensions
            if req.encoding_format:
                payload["encoding_format"] = req.encoding_format

            client = get_http_client()
            resp = await client.post(url, headers=headers, json=payload, timeout=httpx.Timeout(prov.timeout_sec))
            if resp.status_code >= 400:
                raise UpstreamError(resp.status_code, resp.text[:300], cand.display_target)

            data = resp.json()
            usage = data.get("usage") or {}
            ctx.ttft_ms = max(1, int((time.monotonic() - t0) * 1000))
            ctx.prompt_tokens = int(usage.get("prompt_tokens") or sum(estimate_tokens(t) for t in inputs))
            ctx.completion_tokens = 0
            circuit_breakers.record_success(bk)
            await plugin_manager.run_after_response(ctx)
            data["model"] = ctx.logical_model
            return JSONResponse(content=data, headers={"X-OmniGate-Request-Id": ctx.request_id})
        except Exception as exc:
            last_err = exc
            circuit_breakers.record_failure(bk)
            if idx + 1 < len(candidates):
                ctx.fallback_triggered = True
                ctx.add_tag("fallback")
                continue
            await plugin_manager.run_on_error(ctx, exc)
            ctx.status_code = exc.status_code if isinstance(exc, UpstreamError) else 502
            await plugin_manager.run_after_response(ctx)
            return JSONResponse(
                status_code=ctx.status_code,
                content={"error": {"message": f"Embeddings 上游调用失败: {last_err}", "type": "upstream_error"}},
                headers={"X-OmniGate-Request-Id": ctx.request_id},
            )

    return JSONResponse(status_code=503, content={"error": {"message": "无可用模型通道", "type": "service_unavailable"}})
