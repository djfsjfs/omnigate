from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import json
import time
import uuid
from collections.abc import AsyncGenerator
from dataclasses import dataclass
from typing import Any

from fastapi import HTTPException
import httpx

from app.core.alerts import alert_dispatcher
from app.core.circuit_breaker import circuit_breakers
from app.core.http_client import get_http_client
from app.core.plugin_engine import PluginBlockError, PluginContext, RouteCandidate, plugin_manager
from app.core.providers import breaker_key_for_api_key, provider_registry
from app.core.security import validate_upstream_base_url_async


class UpstreamError(Exception):
    def __init__(
        self,
        status_code: int,
        message: str,
        provider_name: str,
        *,
        retry_after_sec: float | None = None,
        non_retryable: bool = False,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.message = message
        self.provider_name = provider_name
        self.retry_after_sec = retry_after_sec
        self.non_retryable = non_retryable


def _parse_retry_after_header(raw: str | None) -> float | None:
    """Parse HTTP Retry-After header (delta-seconds or HTTP-date) into clamped cooldown seconds."""
    if not raw or not raw.strip():
        return None
    val = raw.strip()
    try:
        secs = float(val)
        return max(1.0, min(600.0, secs)) if secs > 0 else None
    except ValueError:
        pass
    try:
        dt = parsedate_to_datetime(val)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        delta = (dt - datetime.now(timezone.utc)).total_seconds()
        return max(1.0, min(600.0, delta)) if delta > 0 else None
    except Exception:
        return None


@dataclass
class StreamDelta:
    content: str = ""
    reasoning_content: str = ""
    tool_calls: list[dict[str, Any]] | None = None
    finish_reason: str | None = None


def _extract_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return " ".join(
            str(part.get("text", ""))
            for part in content
            if isinstance(part, dict) and part.get("type") == "text"
        )
    return ""


def estimate_tokens(text: Any) -> int:
    from app.core.tokenizer import estimate_tokens as _fast_estimate_tokens

    s = _extract_text(text)
    if not s:
        return 0
    return _fast_estimate_tokens(s)


def _extract_reasoning(obj: dict[str, Any] | None) -> str:
    """Extract chain-of-thought text supporting both `reasoning_content` (DeepSeek/DashScope) and `reasoning` (Ollama/OpenRouter/Groq/vLLM)."""
    if not isinstance(obj, dict):
        return ""
    for k in ("reasoning_content", "reasoning"):
        v = obj.get(k)
        if isinstance(v, str) and v:
            return v
    return ""


def _build_upstream_payload(cand: RouteCandidate, ctx: PluginContext, *, stream: bool) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "model": cand.provider_model.upstream_model,
        "messages": ctx.messages,
        "stream": stream,
    }
    if ctx.temperature is not None:
        payload["temperature"] = ctx.temperature
    if ctx.max_tokens is not None:
        payload["max_tokens"] = ctx.max_tokens

    # Passthrough all Agent / OpenAI / Bailian / DeepSeek extended parameters
    # Strip internal OmniGate metadata keys prefixed with "_" so strict upstreams never 400.
    excluded_keys = {"model", "messages", "stream"} if stream else {"model", "messages", "stream", "stream_options"}
    if (ctx.extra_params or {}).get("_thinking_from_anthropic"):
        excluded_keys = excluded_keys | {"thinking", "enable_thinking"}
    for k, v in (ctx.extra_params or {}).items():
        if v is not None and not k.startswith("_") and k not in excluded_keys:
            payload[k] = v

    # BB1: Translate Anthropic `thinking` intent per upstream adapter so strict OpenAI-compatible servers never 400
    anthro_thinking = (ctx.extra_params or {}).get("_anthropic_thinking")
    if isinstance(anthro_thinking, dict):
        ttype = str(anthro_thinking.get("type") or "").strip().lower()
        is_on = ttype in {"enabled", "adaptive"}
        adapter_type = (getattr(cand.provider, "adapter_type", "") or "").strip().lower()
        if adapter_type == "aliyun_dashscope":
            payload["enable_thinking"] = is_on
            budget_tok = anthro_thinking.get("budget_tokens")
            if is_on and isinstance(budget_tok, int) and budget_tok > 0:
                payload["thinking_budget"] = budget_tok
        elif adapter_type in {"volcengine", "zhipu"}:
            payload["thinking"] = {"type": "enabled" if is_on else "disabled"}

    if stream:
        raw_so = payload.get("stream_options")
        if isinstance(raw_so, dict):
            if raw_so.get("include_usage") is False:
                ctx.extra_params["_client_suppress_stream_usage"] = True
            if not raw_so.get("include_usage"):
                payload["stream_options"] = {**raw_so, "include_usage": True}
                ctx.extra_params["_modified_stream_options"] = True
        else:
            payload["stream_options"] = {"include_usage": True}
            ctx.extra_params["_modified_stream_options"] = True

    return payload


def _build_mock_tool_call(ctx: PluginContext) -> list[dict[str, Any]] | None:
    tools = ctx.extra_params.get("tools")
    if not isinstance(tools, list) or not tools:
        return None
    tool_choice = ctx.extra_params.get("tool_choice")
    if tool_choice == "none":
        return None
    # If the last message is already a tool result, generate final answer instead of looping
    if ctx.messages and ctx.messages[-1].get("role") == "tool":
        return None

    chosen = tools[0]
    if isinstance(tool_choice, dict) and tool_choice.get("type") == "function":
        wanted_name = (tool_choice.get("function") or {}).get("name")
        for t in tools:
            if (t.get("function") or {}).get("name") == wanted_name:
                chosen = t
                break

    fn = chosen.get("function") or {}
    fn_name = str(fn.get("name") or "mock_tool")
    props = ((fn.get("parameters") or {}).get("properties") or {})
    user_text = next(
        (_extract_text(m.get("content")) for m in reversed(ctx.messages) if m.get("role") == "user"),
        "",
    )
    args: dict[str, Any] = {}
    for pname, pschema in props.items():
        ptype = (pschema or {}).get("type", "string")
        if ptype in {"integer", "number"}:
            args[pname] = 1
        elif ptype == "boolean":
            args[pname] = True
        else:
            args[pname] = user_text[:40] or f"sample_{pname}"

    return [
        {
            "id": f"call_{uuid.uuid4().hex[:10]}",
            "type": "function",
            "function": {
                "name": fn_name,
                "arguments": json.dumps(args, ensure_ascii=False),
            },
        }
    ]


def _build_mock_reasoning(ctx: PluginContext) -> str:
    thinking_param = ctx.extra_params.get("thinking")
    thinking_enabled = bool(thinking_param) and not (
        isinstance(thinking_param, dict) and str(thinking_param.get("type") or "").strip().lower() == "disabled"
    )
    effort_raw = str(ctx.extra_params.get("reasoning_effort") or "").strip().lower()
    effort_enabled = bool(effort_raw) and effort_raw not in {"none", "off", "disabled"}
    if not (
        ctx.extra_params.get("enable_thinking") is True
        or thinking_enabled
        or effort_enabled
    ):
        return ""
    user_text = next(
        (_extract_text(m.get("content")) for m in reversed(ctx.messages) if m.get("role") == "user"),
        "",
    )
    return f"1. 解析用户意图：「{user_text[:40]}」；\n2. 检查上下文与工具约束；\n3. 生成结构清晰、准确的回复。"


def _build_mock_reply(cand: RouteCandidate, ctx: PluginContext) -> str:
    # Structured JSON output simulation
    resp_fmt = ctx.extra_params.get("response_format")
    if isinstance(resp_fmt, dict) and resp_fmt.get("type") in {"json_object", "json_schema"}:
        user_text = next(
            (_extract_text(m.get("content")) for m in reversed(ctx.messages) if m.get("role") == "user"),
            "",
        )
        return json.dumps(
            {
                "status": "ok",
                "model": cand.provider_model.upstream_model,
                "summary": f"已按结构化 JSON 模式处理：{user_text[:60]}",
            },
            ensure_ascii=False,
        )

    # Tool result follow-up simulation
    if ctx.messages and ctx.messages[-1].get("role") == "tool":
        tool_out = _extract_text(ctx.messages[-1].get("content"))
        return f"已收到工具执行结果（{tool_out[:120]}），结合上下文为您整理最终答复。"

    user_text = next(
        (_extract_text(m.get("content")) for m in reversed(ctx.messages) if m.get("role") == "user"),
        "",
    )
    tag = f"{cand.provider.name} / {cand.provider_model.upstream_model} / Key:{cand.key_label}"
    if "[PHONE_1]" in user_text or "[EMAIL_1]" in user_text or "[ID_CARD_1]" in user_text:
        return (
            f"【{tag}】尊敬的客户您好，已收到您的反馈。\n"
            f"我们已为您登记优先处理，并同步向您在请求中提供的联系方式"
            f"（{'、'.join(ctx.pii_map.keys())}）发送进度通知。\n"
            f"（注：发往上游供应商时敏感信息已打码，返回本地时由 pii_guard 自动还原。）"
        )
    if "GIL" in user_text or "gil" in user_text.lower():
        return (
            f"【{tag}】Python 的 GIL（全局解释器锁）是 CPython 中的互斥锁，"
            f"保证同一时刻只有一个线程执行 Python 字节码；CPU 密集型多线程无法利用多核，但 I/O 密集型异步转发依然高效并发。"
        )
    if "熔断" in user_text or "Circuit" in user_text:
        return (
            f"【{tag}】微服务熔断器包含三种状态：\n"
            f"1. CLOSED（闭合）：正常转发并统计失败次数；\n"
            f"2. OPEN（断开）：失败超阈值后摘除该 Key 并自动切至备用 Key/备用供应商；\n"
            f"3. HALF_OPEN（半开）：冷却期满后放行探活，成功即恢复闭合。"
        )
    return (
        f"【{tag}】已通过 OmniGate 插件化网关收到提问：「{user_text[:80]}」。\n"
        f"在「供应商管理」中为阿里云百炼 / DeepSeek / 自定义供应商填入真实 API Key 并启用，即可直接转发至真实大模型。"
    )


async def _call_single_candidate_non_stream(cand: RouteCandidate, ctx: PluginContext) -> tuple[str, int, int]:
    prov = cand.provider
    adapter = provider_registry.get(prov.adapter_type)

    if adapter.is_mock_mode(prov):
        await asyncio.sleep(0.05)
        p_tok = sum(estimate_tokens(m.get("content")) for m in ctx.messages) + 8
        ctx.response_reasoning = _build_mock_reasoning(ctx)
        mock_tools = _build_mock_tool_call(ctx)
        if mock_tools:
            ctx.response_tool_calls = mock_tools
            ctx.finish_reason = "tool_calls"
            c_tok = estimate_tokens(json.dumps(mock_tools, ensure_ascii=False)) + estimate_tokens(ctx.response_reasoning)
            return "", p_tok, max(1, c_tok)
        reply = _build_mock_reply(cand, ctx)
        ctx.finish_reason = "stop"
        c_tok = estimate_tokens(reply) + estimate_tokens(ctx.response_reasoning)
        return reply, p_tok, max(1, c_tok)

    url = adapter.resolve_endpoint(
        prov,
        "chat",
        cand.provider_model.upstream_model,
        model_override=getattr(cand.provider_model, "upstream_endpoint_override", "") or "",
        stream=False,
    )
    try:
        await validate_upstream_base_url_async(url, prov.adapter_type)
    except HTTPException as exc:
        raise UpstreamError(403, str(exc.detail), cand.display_target, non_retryable=True) from exc

    client = get_http_client()

    # Native Google Gemini REST adapter
    if prov.adapter_type == "gemini":
        from app.core.protocol_translators import openai_to_gemini_payload, parse_gemini_response_chunk

        headers = adapter.build_headers(prov, cand.api_key_secret)
        gem_payload = openai_to_gemini_payload(
            ctx.messages,
            temperature=ctx.temperature,
            max_tokens=ctx.max_tokens,
            extra_params=ctx.extra_params,
        )
        resp = await client.post(url, headers=headers, json=gem_payload, timeout=httpx.Timeout(prov.timeout_sec))
        if resp.status_code >= 400:
            retry_after_sec = _parse_retry_after_header(resp.headers.get("retry-after")) if resp.status_code in {429, 503} else None
            raise UpstreamError(resp.status_code, resp.text[:300], cand.display_target, retry_after_sec=retry_after_sec)
        g_text, g_reason, g_tcs, g_fin, g_usage = parse_gemini_response_chunk(resp.json())
        ctx.response_reasoning = g_reason
        if g_tcs:
            ctx.response_tool_calls = g_tcs
        ctx.finish_reason = g_fin or ("tool_calls" if g_tcs else "stop")
        ctx.cached_tokens = int(g_usage.get("cached_tokens") or 0)
        p_tok = int(g_usage.get("prompt_tokens") or sum(estimate_tokens(m.get("content")) for m in ctx.messages))
        c_tok = int(g_usage.get("completion_tokens") or (estimate_tokens(g_text) + estimate_tokens(g_reason)))
        return g_text, p_tok, max(1, c_tok)

    # Native AWS Bedrock Converse API adapter (pure SigV4)
    if prov.adapter_type == "aws_bedrock":
        from app.core.protocol_translators import (
            openai_to_bedrock_converse_payload,
            parse_bedrock_converse_response,
            parse_bedrock_credentials,
            sign_aws_bedrock_headers,
        )

        ak, sk, region = parse_bedrock_credentials(cand.api_key_secret, url)
        if not ak or not sk:
            raise UpstreamError(
                401,
                "AWS Bedrock API Key 格式应为 ACCESS_KEY:SECRET_KEY[:region]",
                cand.display_target,
                non_retryable=True,
            )
        bd_payload = openai_to_bedrock_converse_payload(
            ctx.messages,
            temperature=ctx.temperature,
            max_tokens=ctx.max_tokens,
            extra_params=ctx.extra_params,
        )
        body_bytes = json.dumps(bd_payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        headers = sign_aws_bedrock_headers(
            method="POST",
            url=url,
            payload_bytes=body_bytes,
            access_key=ak,
            secret_key=sk,
            region=region,
        )
        resp = await client.post(url, headers=headers, content=body_bytes, timeout=httpx.Timeout(prov.timeout_sec))
        if resp.status_code >= 400:
            retry_after_sec = _parse_retry_after_header(resp.headers.get("retry-after")) if resp.status_code in {429, 503} else None
            raise UpstreamError(resp.status_code, resp.text[:300], cand.display_target, retry_after_sec=retry_after_sec)
        b_text, b_tcs, b_fin, b_in, b_out = parse_bedrock_converse_response(resp.json())
        if b_tcs:
            ctx.response_tool_calls = b_tcs
        ctx.finish_reason = b_fin
        p_tok = b_in or sum(estimate_tokens(m.get("content")) for m in ctx.messages)
        c_tok = b_out or estimate_tokens(b_text)
        return b_text, p_tok, max(1, c_tok)

    headers = adapter.build_headers(prov, cand.api_key_secret)
    payload = _build_upstream_payload(cand, ctx, stream=False)

    resp = await client.post(url, headers=headers, json=payload, timeout=httpx.Timeout(prov.timeout_sec))

    if resp.status_code >= 400:
        retry_after_sec = _parse_retry_after_header(resp.headers.get("retry-after")) if resp.status_code in {429, 503} else None
        raise UpstreamError(resp.status_code, resp.text[:300], cand.display_target, retry_after_sec=retry_after_sec)

    data = resp.json()
    if isinstance(data, dict):
        ctx.raw_response_body = data
    if isinstance(data, dict) and data.get("error"):
        err_obj = data["error"]
        err_msg = err_obj.get("message", str(err_obj)) if isinstance(err_obj, dict) else str(err_obj)
        raise UpstreamError(502, f"上游返回业务错误: {err_msg[:300]}", cand.display_target)
    choices = data.get("choices") if isinstance(data, dict) else None
    if not isinstance(choices, list) or not choices:
        raise UpstreamError(502, "上游响应缺少有效 choices 数据", cand.display_target)
    msg = (choices[0].get("message") or {}) if isinstance(choices[0], dict) else {}
    content = msg.get("content") or ""
    ctx.response_reasoning = _extract_reasoning(msg)
    if isinstance(msg.get("tool_calls"), list) and msg["tool_calls"]:
        ctx.response_tool_calls = msg["tool_calls"]
    ctx.finish_reason = (choices[0].get("finish_reason") if isinstance(choices[0], dict) else None) or (
        "tool_calls" if ctx.response_tool_calls else "stop"
    )

    usage = data.get("usage") or {}
    p_tok = int(usage.get("prompt_tokens") or sum(estimate_tokens(m.get("content")) for m in ctx.messages))
    tc_est = estimate_tokens(json.dumps(ctx.response_tool_calls, ensure_ascii=False)) if ctx.response_tool_calls else 0
    c_tok = int(
        usage.get("completion_tokens")
        or (estimate_tokens(content) + estimate_tokens(ctx.response_reasoning) + tc_est)
    )
    details = usage.get("prompt_tokens_details") or {}
    ctx.cached_tokens = int(details.get("cached_tokens") or usage.get("prompt_cache_hit_tokens") or 0)
    ctx.cache_write_tokens = int(
        details.get("cache_creation_tokens") or usage.get("prompt_cache_miss_tokens_write") or 0
    )
    return content, p_tok, max(1, c_tok)


def _resolve_tool_call_index(tc: dict[str, Any], pos: int, acc: dict[int, dict[str, Any]]) -> int:
    """Resolve streaming tool_call index safely even when index is None or omitted across chunks."""
    raw_idx = tc.get("index")
    if raw_idx is not None:
        try:
            return max(0, int(raw_idx))
        except (TypeError, ValueError):
            pass
    tc_id = str(tc.get("id") or "").strip()
    if tc_id:
        for existing_idx, slot in acc.items():
            if slot.get("id") == tc_id:
                return existing_idx
        if pos not in acc:
            return pos
        return (max(acc.keys()) + 1) if acc else 0
    # Continuation chunk with neither index nor id: attach to most recent tool call if pos == 0
    if pos == 0 and acc:
        return max(acc.keys())
    return pos


def _merge_stream_tool_calls(acc: dict[int, dict[str, Any]], deltas: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Assemble incremental OpenAI streaming tool_call deltas and normalize each delta's integer index."""
    normalized: list[dict[str, Any]] = []
    for pos, tc in enumerate(deltas):
        if not isinstance(tc, dict):
            continue
        idx = _resolve_tool_call_index(tc, pos, acc)
        tc_norm = dict(tc)
        tc_norm["index"] = idx
        normalized.append(tc_norm)
        slot = acc.get(idx)
        if slot is None:
            slot = {
                "id": str(tc.get("id") or f"call_{idx}"),
                "type": str(tc.get("type") or "function"),
                "function": {"name": "", "arguments": ""},
            }
            acc[idx] = slot
        else:
            if tc.get("id"):
                slot["id"] = str(tc["id"])
            if tc.get("type"):
                slot["type"] = str(tc["type"])
        fn = tc.get("function")
        if isinstance(fn, dict):
            if fn.get("name"):
                slot["function"]["name"] = str(slot["function"]["name"]) + str(fn["name"])
            if fn.get("arguments"):
                slot["function"]["arguments"] = str(slot["function"]["arguments"]) + str(fn["arguments"])
    return normalized


async def _stream_single_candidate(cand: RouteCandidate, ctx: PluginContext) -> AsyncGenerator[StreamDelta, None]:
    prov = cand.provider
    adapter = provider_registry.get(prov.adapter_type)

    if adapter.is_mock_mode(prov):
        ctx.prompt_tokens = sum(estimate_tokens(m.get("content")) for m in ctx.messages) + 8
        mock_collected = 0
        try:
            reasoning = _build_mock_reasoning(ctx)
            if reasoning:
                for i in range(0, len(reasoning), 12):
                    await asyncio.sleep(0.015)
                    seg = reasoning[i : i + 12]
                    mock_collected += len(seg)
                    yield StreamDelta(reasoning_content=seg)

            mock_tools = _build_mock_tool_call(ctx)
            if mock_tools:
                await asyncio.sleep(0.02)
                stream_tc = [
                    {
                        "index": idx,
                        "id": tc["id"],
                        "type": "function",
                        "function": tc["function"],
                    }
                    for idx, tc in enumerate(mock_tools)
                ]
                ctx.response_tool_calls = mock_tools
                ctx.finish_reason = "tool_calls"
                ctx.completion_tokens = max(
                    1, estimate_tokens(json.dumps(mock_tools, ensure_ascii=False)) + estimate_tokens(reasoning)
                )
                yield StreamDelta(tool_calls=stream_tc, finish_reason="tool_calls")
                return

            reply = _build_mock_reply(cand, ctx)
            step = 8
            for i in range(0, len(reply), step):
                await asyncio.sleep(0.02)
                seg = reply[i : i + step]
                mock_collected += len(seg)
                yield StreamDelta(content=seg)
            ctx.finish_reason = "stop"
            ctx.completion_tokens = max(1, estimate_tokens(reply) + estimate_tokens(reasoning))
            return
        finally:
            if ctx.completion_tokens == 0 and mock_collected > 0:
                ctx.completion_tokens = max(1, mock_collected // 2)

    url = adapter.resolve_endpoint(
        prov,
        "chat",
        cand.provider_model.upstream_model,
        model_override=getattr(cand.provider_model, "upstream_endpoint_override", "") or "",
        stream=True,
    )
    try:
        await validate_upstream_base_url_async(url, prov.adapter_type)
    except HTTPException as exc:
        raise UpstreamError(403, str(exc.detail), cand.display_target, non_retryable=True) from exc

    # Native Gemini SSE streaming adapter
    if prov.adapter_type == "gemini":
        from app.core.protocol_translators import openai_to_gemini_payload, parse_gemini_response_chunk

        headers = adapter.build_headers(prov, cand.api_key_secret)
        gem_payload = openai_to_gemini_payload(
            ctx.messages,
            temperature=ctx.temperature,
            max_tokens=ctx.max_tokens,
            extra_params=ctx.extra_params,
        )
        client = get_http_client()
        stream_timeout = httpx.Timeout(connect=10.0, read=float(prov.timeout_sec), write=30.0, pool=10.0)
        est_p = sum(estimate_tokens(m.get("content")) for m in ctx.messages) + 8
        collected_g = 0
        all_tcs: list[dict[str, Any]] = []
        async with client.stream("POST", url, headers=headers, json=gem_payload, timeout=stream_timeout) as resp:
            if resp.status_code >= 400:
                body = await resp.aread()
                retry_after_sec = _parse_retry_after_header(resp.headers.get("retry-after")) if resp.status_code in {429, 503} else None
                raise UpstreamError(resp.status_code, body.decode("utf-8", errors="ignore")[:300], cand.display_target, retry_after_sec=retry_after_sec)
            async for line in resp.aiter_lines():
                if not line or not line.startswith("data:"):
                    continue
                raw = line[5:].strip()
                if not raw or raw == "[DONE]":
                    continue
                try:
                    chunk_obj = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                g_text, g_reason, g_tcs, g_fin, g_usage = parse_gemini_response_chunk(chunk_obj)
                if g_usage.get("prompt_tokens"):
                    ctx.prompt_tokens = g_usage["prompt_tokens"]
                elif ctx.prompt_tokens == 0:
                    ctx.prompt_tokens = est_p
                if g_usage.get("completion_tokens"):
                    ctx.completion_tokens = g_usage["completion_tokens"]
                if g_usage.get("cached_tokens"):
                    ctx.cached_tokens = g_usage["cached_tokens"]
                if g_fin:
                    ctx.finish_reason = g_fin
                if g_tcs:
                    for idx_tc, tc in enumerate(g_tcs):
                        tc["index"] = len(all_tcs) + idx_tc
                    all_tcs.extend(g_tcs)
                if g_text or g_reason or g_tcs:
                    collected_g += len(g_text) + len(g_reason)
                    yield StreamDelta(content=g_text, reasoning_content=g_reason, tool_calls=g_tcs or None, finish_reason=g_fin)
        if all_tcs:
            ctx.response_tool_calls = all_tcs
        if ctx.completion_tokens == 0 and collected_g > 0:
            ctx.completion_tokens = max(1, collected_g // 2)
        return

    # AWS Bedrock Converse (emulate stream from non-stream converse response)
    if prov.adapter_type == "aws_bedrock":
        b_text, p_tok, c_tok = await _call_single_candidate_non_stream(cand, ctx)
        ctx.prompt_tokens = p_tok
        ctx.completion_tokens = c_tok
        if ctx.response_tool_calls:
            yield StreamDelta(
                content=b_text,
                tool_calls=[{**tc, "index": i} for i, tc in enumerate(ctx.response_tool_calls)],
                finish_reason=ctx.finish_reason,
            )
        else:
            yield StreamDelta(content=b_text, finish_reason=ctx.finish_reason)
        return

    headers = adapter.build_headers(prov, cand.api_key_secret)
    payload = _build_upstream_payload(cand, ctx, stream=True)

    est_prompt_tokens = sum(estimate_tokens(m.get("content")) for m in ctx.messages) + 8
    collected_len = 0
    merged_tool_calls: dict[int, dict[str, Any]] = {}

    client = get_http_client()
    # Segmented timeout: short connect/pool timeout, per-chunk read timeout so long
    # reasoning/streaming generations are never killed prematurely while chunks flow.
    stream_timeout = httpx.Timeout(connect=10.0, read=float(prov.timeout_sec), write=30.0, pool=10.0)
    auto_injected_stream_opt = bool(ctx.extra_params.pop("_modified_stream_options", False))

    async def _stream_once(req_payload: dict[str, Any]) -> AsyncGenerator[StreamDelta, None]:
        nonlocal collected_len
        async with client.stream("POST", url, headers=headers, json=req_payload, timeout=stream_timeout) as resp:
            if resp.status_code >= 400:
                body = await resp.aread()
                retry_after_sec = _parse_retry_after_header(resp.headers.get("retry-after")) if resp.status_code in {429, 503} else None
                raise UpstreamError(
                    resp.status_code,
                    body.decode("utf-8", errors="ignore")[:300],
                    cand.display_target,
                    retry_after_sec=retry_after_sec,
                )

            ctype = (resp.headers.get("content-type") or "").lower()
            if "application/json" in ctype:
                body = await resp.aread()
                try:
                    data = json.loads(body.decode("utf-8", errors="ignore"))
                except json.JSONDecodeError as exc:
                    raise UpstreamError(502, f"上游返回非法 JSON 响应: {body.decode('utf-8', errors='ignore')[:200]}", cand.display_target) from exc
                if isinstance(data, dict) and data.get("error"):
                    err_obj = data["error"]
                    err_msg = err_obj.get("message", str(err_obj)) if isinstance(err_obj, dict) else str(err_obj)
                    raise UpstreamError(502, f"上游返回业务错误: {err_msg[:300]}", cand.display_target)
                choices = data.get("choices") if isinstance(data, dict) else None
                if not isinstance(choices, list) or not choices:
                    raise UpstreamError(502, "上游返回 JSON 但缺少有效 choices 数据", cand.display_target)
                ctx.prompt_tokens = est_prompt_tokens
                usage = data.get("usage") if isinstance(data, dict) else None
                if isinstance(usage, dict):
                    if usage.get("prompt_tokens"):
                        ctx.prompt_tokens = int(usage["prompt_tokens"])
                    if usage.get("completion_tokens"):
                        ctx.completion_tokens = int(usage["completion_tokens"])
                    details = usage.get("prompt_tokens_details") or {}
                    cached = details.get("cached_tokens") or usage.get("prompt_cache_hit_tokens")
                    if cached:
                        ctx.cached_tokens = int(cached)
                    cache_write = details.get("cache_creation_tokens") or usage.get("prompt_cache_miss_tokens_write")
                    if cache_write:
                        ctx.cache_write_tokens = int(cache_write)
                choice0 = choices[0] if isinstance(choices[0], dict) else {}
                msg = choice0.get("message") or {}
                fin = choice0.get("finish_reason")
                if fin:
                    ctx.finish_reason = str(fin)
                text = msg.get("content") or ""
                reasoning = _extract_reasoning(msg)
                raw_tcs = msg.get("tool_calls")
                norm_tcs = _merge_stream_tool_calls(merged_tool_calls, raw_tcs) if isinstance(raw_tcs, list) else None
                collected_len += len(text) + len(reasoning) + (len(json.dumps(norm_tcs, ensure_ascii=False)) if norm_tcs else 0)
                yield StreamDelta(
                    content=text,
                    reasoning_content=reasoning,
                    tool_calls=norm_tcs,
                    finish_reason=fin,
                )
                return

            saw_data_line = False
            async for line in resp.aiter_lines():
                if not line:
                    continue
                if not line.startswith("data:"):
                    continue
                saw_data_line = True
                raw = line[5:].strip()
                if raw == "[DONE]":
                    break
                try:
                    chunk_obj = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                if isinstance(chunk_obj, dict) and chunk_obj.get("error"):
                    err_obj = chunk_obj["error"]
                    err_msg = err_obj.get("message", str(err_obj)) if isinstance(err_obj, dict) else str(err_obj)
                    raise UpstreamError(502, f"上游流式返回错误: {err_msg[:300]}", cand.display_target)
                if ctx.prompt_tokens == 0:
                    ctx.prompt_tokens = est_prompt_tokens
                usage = chunk_obj.get("usage") if isinstance(chunk_obj, dict) else None
                if isinstance(usage, dict):
                    if usage.get("prompt_tokens"):
                        ctx.prompt_tokens = int(usage["prompt_tokens"])
                    if usage.get("completion_tokens"):
                        ctx.completion_tokens = int(usage["completion_tokens"])
                    details = usage.get("prompt_tokens_details") or {}
                    cached = details.get("cached_tokens") or usage.get("prompt_cache_hit_tokens")
                    if cached:
                        ctx.cached_tokens = int(cached)
                    cache_write = details.get("cache_creation_tokens") or usage.get("prompt_cache_miss_tokens_write")
                    if cache_write:
                        ctx.cache_write_tokens = int(cache_write)
                choices = chunk_obj.get("choices") if isinstance(chunk_obj, dict) else None
                if isinstance(choices, list) and choices:
                    choice0 = choices[0] if isinstance(choices[0], dict) else {}
                    delta = choice0.get("delta") or {}
                    fin = choice0.get("finish_reason")
                    if fin:
                        ctx.finish_reason = str(fin)
                    text = delta.get("content") or ""
                    reasoning = _extract_reasoning(delta)
                    tool_calls = delta.get("tool_calls")
                    if text or reasoning or tool_calls:
                        tc_chars = 0
                        norm_tcs = None
                        if isinstance(tool_calls, list):
                            norm_tcs = _merge_stream_tool_calls(merged_tool_calls, tool_calls)
                            for tc in norm_tcs:
                                if isinstance(tc, dict) and isinstance(tc.get("function"), dict):
                                    tc_chars += len(str(tc["function"].get("arguments") or "")) + len(
                                        str(tc["function"].get("name") or "")
                                    )
                        collected_len += len(text) + len(reasoning) + tc_chars
                        yield StreamDelta(
                            content=text,
                            reasoning_content=reasoning,
                            tool_calls=norm_tcs,
                            finish_reason=fin,
                        )
            if not saw_data_line:
                raise UpstreamError(502, "上游 SSE 响应为空或非 SSE 文本，未收到任何有效 data 帧", cand.display_target)

    try:
        try:
            async for item in _stream_once(payload):
                yield item
        except UpstreamError as exc:
            if auto_injected_stream_opt and exc.status_code in {400, 422}:
                # Auto-fallback for legacy OpenAI-compatible servers that reject stream_options
                orig_so = ctx.extra_params.get("stream_options")
                if orig_so is not None:
                    fallback_payload = {**payload, "stream_options": orig_so}
                else:
                    fallback_payload = {k: v for k, v in payload.items() if k != "stream_options"}
                async for item in _stream_once(fallback_payload):
                    yield item
            else:
                raise
    finally:
        if merged_tool_calls:
            ctx.response_tool_calls = [merged_tool_calls[k] for k in sorted(merged_tool_calls)]
        if ctx.completion_tokens == 0 and collected_len > 0:
            ctx.completion_tokens = max(1, collected_len // 2)


_NON_RETRYABLE_UPSTREAM_CODES = {400, 404, 413, 415, 422}


_DEFAULT_OUTPUT_BLOCK_MSG = "【安全合规拦截】模型输出包含敏感凭证或违规内容，已被网关安全护栏拦截。"


def _restore_tool_calls_pii_with_block(
    ctx: PluginContext,
    tool_calls: list[dict[str, Any]] | None,
    *,
    streaming: bool = False,
) -> tuple[list[dict[str, Any]] | None, str | None]:
    """Process tool_call arguments through stream plugins and capture the exact block message if tripped."""
    if not tool_calls:
        return tool_calls, None
    out: list[dict[str, Any]] = []
    block_msg: str | None = None
    for pos, tc in enumerate(tool_calls):
        tc_copy = dict(tc)
        fn = tc_copy.get("function")
        if isinstance(fn, dict):
            fn_copy = dict(fn)
            args = fn_copy.get("arguments")
            if isinstance(args, str) and args:
                raw_idx = tc_copy.get("index")
                ch_idx = pos if raw_idx is None else raw_idx
                ch = f"tool_args_{ch_idx}"
                was_blocked = "output_blocked" in ctx.tags
                processed = plugin_manager.run_on_stream_chunk(ctx, args, channel=ch)
                flushed = ""
                if not streaming:
                    flushed = plugin_manager.flush_stream_chunks(ctx, channel=ch)
                if not was_blocked and "output_blocked" in ctx.tags:
                    block_msg = (flushed or processed or _DEFAULT_OUTPUT_BLOCK_MSG).strip()
                    return [], block_msg
                fn_copy["arguments"] = processed + flushed
            tc_copy["function"] = fn_copy
        out.append(tc_copy)
    return out, block_msg


def _restore_tool_calls_pii(
    ctx: PluginContext,
    tool_calls: list[dict[str, Any]] | None,
    *,
    streaming: bool = False,
) -> list[dict[str, Any]] | None:
    out, _ = _restore_tool_calls_pii_with_block(ctx, tool_calls, streaming=streaming)
    return out


def _reset_attempt_ctx(ctx: PluginContext) -> None:
    ctx.prompt_tokens = 0
    ctx.completion_tokens = 0
    ctx.cached_tokens = 0
    ctx.cache_write_tokens = 0
    ctx.finish_reason = "stop"
    ctx.raw_response_text = ""
    ctx.raw_response_reasoning = ""
    ctx.response_text = ""
    ctx.response_reasoning = ""
    ctx.response_tool_calls.clear()
    ctx.pii_stream_buffers.clear()
    ctx.output_guard_buffers.clear()


async def execute_non_stream_with_fallback(ctx: PluginContext) -> str:
    from app.core.adaptive_router import adaptive_router

    if ctx.short_circuit_text is not None:
        ctx.ttft_ms = max(1, int((time.monotonic() - ctx.started_at) * 1000))
        ctx.raw_response_text = ctx.short_circuit_text
        was_blocked_c = "output_blocked" in ctx.tags
        restored = plugin_manager.run_on_stream_chunk(ctx, ctx.short_circuit_text, channel="content")
        flushed_c = plugin_manager.flush_stream_chunks(ctx, channel="content")
        if "output_blocked" in ctx.tags and not was_blocked_c and flushed_c:
            restored = flushed_c
        else:
            restored += flushed_c
        if ctx.response_reasoning:
            ctx.raw_response_reasoning = ctx.response_reasoning
            was_blocked_r = "output_blocked" in ctx.tags
            r_txt = plugin_manager.run_on_stream_chunk(ctx, ctx.response_reasoning, channel="reasoning")
            was_blocked_r_after = "output_blocked" in ctx.tags
            flushed_r = plugin_manager.flush_stream_chunks(ctx, channel="reasoning")
            if "output_blocked" in ctx.tags:
                if not was_blocked_r:
                    restored = (flushed_r if (not was_blocked_r_after and flushed_r) else r_txt) or _DEFAULT_OUTPUT_BLOCK_MSG
                ctx.response_reasoning = ""
                ctx.response_tool_calls = []
                ctx.finish_reason = "stop"
            else:
                ctx.response_reasoning = r_txt + flushed_r
        ctx.response_text = restored
        return ctx.response_text

    candidates = ctx.route_candidates or ([ctx.selected_candidate] if ctx.selected_candidate else [])
    last_error: Exception | None = None

    for idx, cand in enumerate(candidates):
        _reset_attempt_ctx(ctx)
        ctx.selected_candidate = cand
        bk = breaker_key_for_api_key(cand.provider.name, cand.key_label)
        will_simulate_429 = bool(ctx.simulate_429 and idx == 0 and len(candidates) > 1)
        probe_token: str | None = None
        if not will_simulate_429:
            avail, probe_token = circuit_breakers.acquire_slot(bk, probe_timeout_sec=cand.provider.timeout_sec)
            if not avail:
                if idx + 1 < len(candidates):
                    ctx.fallback_triggered = True
                    ctx.add_tag("fallback")
                    continue
                err = UpstreamError(503, f"候选 Key 处于熔断或半开探活占用中：{cand.display_target}", cand.display_target)
                await plugin_manager.run_on_error(ctx, err)
                raise err
        t_start = time.monotonic()
        is_simulated_429 = False
        probe_resolved = will_simulate_429 or (probe_token is None)
        try:
            if will_simulate_429:
                is_simulated_429 = True
                raise UpstreamError(429, "Simulated 429 Too Many Requests", cand.display_target)

            raw_text, p_tok, c_tok = await _call_single_candidate_non_stream(cand, ctx)
            ctx.ttft_ms = max(1, int((time.monotonic() - t_start) * 1000))
            ctx.prompt_tokens = p_tok
            ctx.completion_tokens = c_tok
            ctx.raw_response_text = raw_text
            ctx.raw_response_reasoning = ctx.response_reasoning

            restored = ""
            if raw_text:
                was_blocked_chunk = "output_blocked" in ctx.tags
                restored = plugin_manager.run_on_stream_chunk(ctx, raw_text, channel="content")
                flushed = plugin_manager.flush_stream_chunks(ctx, channel="content")
                if "output_blocked" in ctx.tags and not was_blocked_chunk and flushed:
                    restored = flushed
                else:
                    restored += flushed
            if ctx.response_reasoning:
                was_blocked = "output_blocked" in ctx.tags
                r_txt = plugin_manager.run_on_stream_chunk(ctx, ctx.response_reasoning, channel="reasoning")
                was_blocked_after = "output_blocked" in ctx.tags
                flushed_r = plugin_manager.flush_stream_chunks(ctx, channel="reasoning")
                if "output_blocked" in ctx.tags:
                    if not was_blocked:
                        restored = (flushed_r if (not was_blocked_after and flushed_r) else r_txt) or _DEFAULT_OUTPUT_BLOCK_MSG
                    ctx.response_reasoning = ""
                    ctx.response_tool_calls = []
                    ctx.finish_reason = "stop"
                else:
                    ctx.response_reasoning = r_txt + flushed_r
            if ctx.response_tool_calls:
                was_blocked = "output_blocked" in ctx.tags
                processed_tools, tc_block_msg = _restore_tool_calls_pii_with_block(
                    ctx, ctx.response_tool_calls, streaming=False
                )
                if "output_blocked" in ctx.tags:
                    if not was_blocked:
                        restored = tc_block_msg or _DEFAULT_OUTPUT_BLOCK_MSG
                    ctx.response_reasoning = ""
                    ctx.response_tool_calls = []
                    ctx.finish_reason = "stop"
                else:
                    ctx.response_tool_calls = processed_tools or []

            ctx.response_text = restored
            circuit_breakers.record_success(bk)
            probe_resolved = True
            return restored
        except PluginBlockError:
            if not probe_resolved and probe_token is not None:
                circuit_breakers.release_probe(bk, probe_token)
                probe_resolved = True
            raise
        except Exception as exc:
            last_error = exc
            elapsed_ms = (time.monotonic() - t_start) * 1000
            # Client 4xx errors (e.g. 400 invalid params) must NOT trip circuit breaker or retry backup keys
            if isinstance(exc, UpstreamError) and (exc.non_retryable or exc.status_code in _NON_RETRYABLE_UPSTREAM_CODES):
                if not probe_resolved and probe_token is not None:
                    circuit_breakers.release_probe(bk, probe_token)
                    probe_resolved = True
                await plugin_manager.run_on_error(ctx, exc)
                raise

            if is_simulated_429:
                state = "SIMULATED"
            else:
                adaptive_router.record_outcome(
                    cand.provider_model.id,
                    elapsed_ms,
                    False,
                    label=f"{cand.provider.name}/{cand.provider_model.model_name}",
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
                        detail=f"最近错误：{exc}",
                    )
            if idx + 1 < len(candidates):
                nxt = candidates[idx + 1]
                ctx.fallback_triggered = True
                ctx.fallback_reason = str(exc)
                ctx.add_tag("fallback")
                ctx.add_trace(
                    "router_fallback",
                    50,
                    "pre",
                    "warn",
                    f"{cand.display_target} 失败（{exc}，熔断 {state}）→ 自动切备用 {nxt.display_target}",
                    elapsed_ms,
                )
                continue
            await plugin_manager.run_on_error(ctx, exc)
            err_status = exc.status_code if isinstance(exc, UpstreamError) else 502
            raise UpstreamError(err_status, f"所有候选 Key/供应商均失败，最后错误: {last_error}", cand.display_target) from exc
        finally:
            if not probe_resolved and probe_token is not None:
                circuit_breakers.release_probe(bk, probe_token)

    raise UpstreamError(503, "无可用供应商或 API Key", "none")


async def execute_stream_with_fallback(ctx: PluginContext) -> AsyncGenerator[StreamDelta, None]:
    from app.core.adaptive_router import adaptive_router

    if ctx.short_circuit_text is not None:
        ctx.ttft_ms = max(1, int((time.monotonic() - ctx.started_at) * 1000))
        ctx.raw_response_text = ctx.short_circuit_text
        was_blocked_c = "output_blocked" in ctx.tags
        restored = plugin_manager.run_on_stream_chunk(ctx, ctx.short_circuit_text, channel="content")
        flushed_c = plugin_manager.flush_stream_chunks(ctx, channel="content")
        if "output_blocked" in ctx.tags and not was_blocked_c and flushed_c:
            restored = flushed_c
        else:
            restored += flushed_c
        if ctx.response_reasoning:
            ctx.raw_response_reasoning = ctx.response_reasoning
            was_blocked_r = "output_blocked" in ctx.tags
            restored_reasoning = plugin_manager.run_on_stream_chunk(ctx, ctx.response_reasoning, channel="reasoning")
            was_blocked_r_after = "output_blocked" in ctx.tags
            flushed_r = plugin_manager.flush_stream_chunks(ctx, channel="reasoning")
            if "output_blocked" in ctx.tags:
                if not was_blocked_r:
                    restored = (flushed_r if (not was_blocked_r_after and flushed_r) else restored_reasoning) or _DEFAULT_OUTPUT_BLOCK_MSG
                ctx.response_reasoning = ""
                ctx.response_tool_calls = []
                ctx.finish_reason = "stop"
            else:
                ctx.response_reasoning = restored_reasoning + flushed_r
                yield StreamDelta(reasoning_content=ctx.response_reasoning)
        ctx.response_text = restored
        yield StreamDelta(content=restored)
        return

    candidates = ctx.route_candidates or ([ctx.selected_candidate] if ctx.selected_candidate else [])
    last_error: Exception | None = None

    for idx, cand in enumerate(candidates):
        _reset_attempt_ctx(ctx)
        ctx.selected_candidate = cand
        bk = breaker_key_for_api_key(cand.provider.name, cand.key_label)
        will_simulate_429 = bool(ctx.simulate_429 and idx == 0 and len(candidates) > 1)
        probe_token: str | None = None
        if not will_simulate_429:
            avail, probe_token = circuit_breakers.acquire_slot(bk, probe_timeout_sec=cand.provider.timeout_sec)
            if not avail:
                if idx + 1 < len(candidates):
                    ctx.fallback_triggered = True
                    ctx.add_tag("fallback")
                    continue
                err = UpstreamError(503, f"候选 Key 处于熔断或半开探活占用中：{cand.display_target}", cand.display_target)
                await plugin_manager.run_on_error(ctx, err)
                raise err
        t_start = time.monotonic()
        received_first_delta = False
        emitted_to_client = False
        raw_text_buf: list[str] = []
        raw_reason_buf: list[str] = []
        text_buf: list[str] = []
        reason_buf: list[str] = []
        seen_tool_channels: set[str] = set()
        is_simulated_429 = False
        probe_resolved = will_simulate_429 or (probe_token is None)
        try:
            if will_simulate_429:
                is_simulated_429 = True
                raise UpstreamError(429, "Simulated 429 Too Many Requests", cand.display_target)

            ttft_timeout_sec = float(getattr(cand.provider_model, "ttft_timeout_sec", 0) or 0)
            stream_gen = _stream_single_candidate(cand, ctx)
            try:
                while True:
                    try:
                        if not received_first_delta and ttft_timeout_sec > 0:
                            raw_delta = await asyncio.wait_for(stream_gen.__anext__(), timeout=ttft_timeout_sec)
                        else:
                            raw_delta = await stream_gen.__anext__()
                    except StopAsyncIteration:
                        break
                    except asyncio.TimeoutError as t_exc:
                        ctx.add_tag("ttft_timeout")
                        raise UpstreamError(
                            504,
                            f"首字响应超时 (>{int(ttft_timeout_sec) if ttft_timeout_sec.is_integer() else ttft_timeout_sec}s)",
                            cand.display_target,
                        ) from t_exc

                    if not received_first_delta:
                        ctx.ttft_ms = max(1, int((time.monotonic() - t_start) * 1000))
                        received_first_delta = True
                    if raw_delta.content:
                        raw_text_buf.append(raw_delta.content)
                    if raw_delta.reasoning_content:
                        raw_reason_buf.append(raw_delta.reasoning_content)
                    was_blocked_before = "output_blocked" in ctx.tags
                    content = (
                        plugin_manager.run_on_stream_chunk(ctx, raw_delta.content, channel="content")
                        if raw_delta.content
                        else ""
                    )
                    if not was_blocked_before and "output_blocked" in ctx.tags:
                        block_msg = content or _DEFAULT_OUTPUT_BLOCK_MSG
                        text_buf.append(block_msg)
                        ctx.response_tool_calls = []
                        ctx.finish_reason = "stop"
                        emitted_to_client = True
                        yield StreamDelta(content=block_msg, finish_reason="stop")
                        break

                    was_blocked_r = "output_blocked" in ctx.tags
                    reasoning = (
                        plugin_manager.run_on_stream_chunk(ctx, raw_delta.reasoning_content, channel="reasoning")
                        if raw_delta.reasoning_content
                        else ""
                    )
                    if not was_blocked_r and "output_blocked" in ctx.tags:
                        block_msg = reasoning or _DEFAULT_OUTPUT_BLOCK_MSG
                        text_buf.append(block_msg)
                        ctx.response_tool_calls = []
                        ctx.finish_reason = "stop"
                        emitted_to_client = True
                        yield StreamDelta(content=block_msg, finish_reason="stop")
                        break

                    restored_tools, tc_block_msg = _restore_tool_calls_pii_with_block(
                        ctx, raw_delta.tool_calls, streaming=True
                    )
                    if tc_block_msg is not None:
                        text_buf.append(tc_block_msg)
                        ctx.response_tool_calls = []
                        ctx.finish_reason = "stop"
                        emitted_to_client = True
                        yield StreamDelta(content=tc_block_msg, finish_reason="stop")
                        break
                    if raw_delta.tool_calls:
                        for pos, tc in enumerate(raw_delta.tool_calls):
                            if isinstance(tc, dict):
                                raw_idx = tc.get("index")
                                seen_tool_channels.add(f"tool_args_{pos if raw_idx is None else raw_idx}")
                    if content:
                        text_buf.append(content)
                    if reasoning:
                        reason_buf.append(reasoning)
                    if content or reasoning or restored_tools or raw_delta.finish_reason:
                        emitted_to_client = True
                        yield StreamDelta(
                            content=content,
                            reasoning_content=reasoning,
                            tool_calls=restored_tools,
                            finish_reason=raw_delta.finish_reason,
                        )
            finally:
                await stream_gen.aclose()

            # Flush any trailing buffered characters (e.g. incomplete '[' prefix) at stream end
            if "output_blocked" not in ctx.tags:
                was_blocked_fc = "output_blocked" in ctx.tags
                tail_content = plugin_manager.flush_stream_chunks(ctx, channel="content")
                if not was_blocked_fc and "output_blocked" in ctx.tags:
                    block_msg = tail_content or _DEFAULT_OUTPUT_BLOCK_MSG
                    text_buf.append(block_msg)
                    ctx.response_tool_calls = []
                    ctx.finish_reason = "stop"
                    yield StreamDelta(content=block_msg, finish_reason="stop")
                else:
                    was_blocked_fr = "output_blocked" in ctx.tags
                    tail_reasoning = plugin_manager.flush_stream_chunks(ctx, channel="reasoning")
                    if not was_blocked_fr and "output_blocked" in ctx.tags:
                        block_msg = tail_reasoning or _DEFAULT_OUTPUT_BLOCK_MSG
                        text_buf.append(block_msg)
                        ctx.response_tool_calls = []
                        ctx.finish_reason = "stop"
                        yield StreamDelta(content=block_msg, finish_reason="stop")
                    else:
                        tail_tools: list[dict[str, Any]] = []
                        tc_flush_block: str | None = None
                        for ch in sorted(seen_tool_channels):
                            was_blocked_ft = "output_blocked" in ctx.tags
                            t_tail = plugin_manager.flush_stream_chunks(ctx, channel=ch)
                            if not was_blocked_ft and "output_blocked" in ctx.tags:
                                tc_flush_block = t_tail or _DEFAULT_OUTPUT_BLOCK_MSG
                                break
                            if t_tail:
                                tc_idx = int(ch.rsplit("_", 1)[1])
                                tail_tools.append({"index": tc_idx, "function": {"arguments": t_tail}})
                        if tc_flush_block is not None:
                            text_buf.append(tc_flush_block)
                            ctx.response_tool_calls = []
                            ctx.finish_reason = "stop"
                            yield StreamDelta(content=tc_flush_block, finish_reason="stop")
                        else:
                            if tail_content:
                                text_buf.append(tail_content)
                            if tail_reasoning:
                                reason_buf.append(tail_reasoning)
                            if tail_content or tail_reasoning or tail_tools:
                                yield StreamDelta(
                                    content=tail_content,
                                    reasoning_content=tail_reasoning,
                                    tool_calls=tail_tools or None,
                                )

            ctx.raw_response_text = "".join(raw_text_buf)
            ctx.raw_response_reasoning = "".join(raw_reason_buf)
            ctx.response_text = "".join(text_buf)
            ctx.response_reasoning = "" if "output_blocked" in ctx.tags else "".join(reason_buf)
            if "output_blocked" in ctx.tags:
                ctx.response_tool_calls = []
                ctx.finish_reason = "stop"
            elif ctx.response_tool_calls:
                # Re-run full restoration on assembled tool_calls for accurate final record
                ctx.response_tool_calls = _restore_tool_calls_pii(ctx, ctx.response_tool_calls, streaming=False) or []
            circuit_breakers.record_success(bk)
            probe_resolved = True
            return
        except PluginBlockError:
            ctx.pii_stream_buffers.clear()
            ctx.output_guard_buffers.clear()
            if not probe_resolved and probe_token is not None:
                circuit_breakers.release_probe(bk, probe_token)
                probe_resolved = True
            raise
        except Exception as exc:
            last_error = exc
            elapsed_ms = (time.monotonic() - t_start) * 1000
            ctx.pii_stream_buffers.clear()
            ctx.output_guard_buffers.clear()
            if not received_first_delta:
                ctx.prompt_tokens = 0
                ctx.completion_tokens = 0
                ctx.cached_tokens = 0
                ctx.cache_write_tokens = 0
            if not emitted_to_client:
                ctx.response_tool_calls.clear()
            if isinstance(exc, UpstreamError) and (exc.non_retryable or exc.status_code in _NON_RETRYABLE_UPSTREAM_CODES):
                if not probe_resolved and probe_token is not None:
                    circuit_breakers.release_probe(bk, probe_token)
                    probe_resolved = True
                await plugin_manager.run_on_error(ctx, exc)
                raise

            if is_simulated_429:
                state = "SIMULATED"
            else:
                adaptive_router.record_outcome(
                    cand.provider_model.id,
                    elapsed_ms,
                    False,
                    label=f"{cand.provider.name}/{cand.provider_model.model_name}",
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
                        detail=f"最近错误：{exc}",
                    )
            if not emitted_to_client and idx + 1 < len(candidates):
                nxt = candidates[idx + 1]
                ctx.fallback_triggered = True
                ctx.fallback_reason = str(exc)
                ctx.add_tag("fallback")
                ctx.add_trace(
                    "router_fallback",
                    50,
                    "pre",
                    "warn",
                    f"{cand.display_target} 失败（{exc}，熔断 {state}）→ 自动切备用 {nxt.display_target}",
                    elapsed_ms,
                )
                continue
            await plugin_manager.run_on_error(ctx, exc)
            err_status = exc.status_code if isinstance(exc, UpstreamError) else 502
            raise UpstreamError(err_status, f"流式转发失败: {last_error}", cand.display_target) from exc
        finally:
            if not probe_resolved and probe_token is not None:
                circuit_breakers.release_probe(bk, probe_token)
            if raw_text_buf and not ctx.raw_response_text:
                ctx.raw_response_text = "".join(raw_text_buf)
            if raw_reason_buf and not ctx.raw_response_reasoning:
                ctx.raw_response_reasoning = "".join(raw_reason_buf)
            if text_buf and not ctx.response_text:
                ctx.response_text = "".join(text_buf)
            if reason_buf and not ctx.response_reasoning:
                ctx.response_reasoning = "".join(reason_buf)

    raise UpstreamError(503, "无可用供应商或 API Key", "none")
