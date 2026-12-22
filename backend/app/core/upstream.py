from __future__ import annotations

import asyncio
import json
import time
import uuid
from collections.abc import AsyncGenerator
from dataclasses import dataclass
from typing import Any

import httpx

from app.core.alerts import alert_dispatcher
from app.core.circuit_breaker import circuit_breakers
from app.core.http_client import get_http_client
from app.core.plugin_engine import PluginContext, RouteCandidate, plugin_manager
from app.core.providers import breaker_key_for_api_key, provider_registry


class UpstreamError(Exception):
    def __init__(self, status_code: int, message: str, provider_name: str) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.message = message
        self.provider_name = provider_name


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
    s = _extract_text(text)
    if not s:
        return 0
    return max(1, len(s) // 2)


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
    for k, v in (ctx.extra_params or {}).items():
        if v is not None and k not in {"model", "messages", "stream"}:
            payload[k] = v

    if stream and "stream_options" not in payload:
        payload["stream_options"] = {"include_usage": True}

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
    if not (
        ctx.extra_params.get("enable_thinking")
        or ctx.extra_params.get("reasoning_effort")
        or ctx.extra_params.get("thinking")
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

    url = adapter.chat_endpoint(prov)
    headers = adapter.build_headers(prov, cand.api_key_secret)
    payload = _build_upstream_payload(cand, ctx, stream=False)

    client = get_http_client()
    resp = await client.post(url, headers=headers, json=payload, timeout=httpx.Timeout(prov.timeout_sec))

    if resp.status_code >= 400:
        raise UpstreamError(resp.status_code, resp.text[:300], cand.display_target)

    data = resp.json()
    choices = data.get("choices") or []
    msg = choices[0].get("message", {}) if choices else {}
    content = msg.get("content") or ""
    ctx.response_reasoning = msg.get("reasoning_content") or ""
    if isinstance(msg.get("tool_calls"), list) and msg["tool_calls"]:
        ctx.response_tool_calls = msg["tool_calls"]
    ctx.finish_reason = (choices[0].get("finish_reason") if choices else None) or (
        "tool_calls" if ctx.response_tool_calls else "stop"
    )

    usage = data.get("usage") or {}
    p_tok = int(usage.get("prompt_tokens") or sum(estimate_tokens(m.get("content")) for m in ctx.messages))
    c_tok = int(usage.get("completion_tokens") or (estimate_tokens(content) + estimate_tokens(ctx.response_reasoning)))
    details = usage.get("prompt_tokens_details") or {}
    ctx.cached_tokens = int(details.get("cached_tokens") or usage.get("prompt_cache_hit_tokens") or 0)
    ctx.cache_write_tokens = int(
        details.get("cache_creation_tokens") or usage.get("prompt_cache_miss_tokens_write") or 0
    )
    return content, p_tok, max(1, c_tok)


async def _stream_single_candidate(cand: RouteCandidate, ctx: PluginContext) -> AsyncGenerator[StreamDelta, None]:
    prov = cand.provider
    adapter = provider_registry.get(prov.adapter_type)

    if adapter.is_mock_mode(prov):
        ctx.prompt_tokens = sum(estimate_tokens(m.get("content")) for m in ctx.messages) + 8
        reasoning = _build_mock_reasoning(ctx)
        if reasoning:
            for i in range(0, len(reasoning), 12):
                await asyncio.sleep(0.015)
                yield StreamDelta(reasoning_content=reasoning[i : i + 12])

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
            yield StreamDelta(content=reply[i : i + step])
        ctx.finish_reason = "stop"
        ctx.completion_tokens = max(1, estimate_tokens(reply) + estimate_tokens(reasoning))
        return

    url = adapter.chat_endpoint(prov)
    headers = adapter.build_headers(prov, cand.api_key_secret)
    payload = _build_upstream_payload(cand, ctx, stream=True)

    ctx.prompt_tokens = sum(estimate_tokens(m.get("content")) for m in ctx.messages) + 8
    collected_len = 0

    client = get_http_client()
    async with client.stream("POST", url, headers=headers, json=payload, timeout=httpx.Timeout(prov.timeout_sec)) as resp:
        if resp.status_code >= 400:
            body = await resp.aread()
            raise UpstreamError(resp.status_code, body.decode("utf-8", errors="ignore")[:300], cand.display_target)

        async for line in resp.aiter_lines():
            if not line or not line.startswith("data:"):
                continue
            raw = line[5:].strip()
            if raw == "[DONE]":
                break
            try:
                chunk_obj = json.loads(raw)
            except json.JSONDecodeError:
                continue
            usage = chunk_obj.get("usage")
            if isinstance(usage, dict):
                if usage.get("prompt_tokens"):
                    ctx.prompt_tokens = int(usage["prompt_tokens"])
                if usage.get("completion_tokens"):
                    ctx.completion_tokens = int(usage["completion_tokens"])
                details = usage.get("prompt_tokens_details") or {}
                cached = details.get("cached_tokens") or usage.get("prompt_cache_hit_tokens")
                if cached:
                    ctx.cached_tokens = int(cached)
            choices = chunk_obj.get("choices") or []
            if choices:
                choice0 = choices[0]
                delta = choice0.get("delta") or {}
                fin = choice0.get("finish_reason")
                if fin:
                    ctx.finish_reason = str(fin)
                text = delta.get("content") or ""
                reasoning = delta.get("reasoning_content") or ""
                tool_calls = delta.get("tool_calls")
                if text or reasoning or tool_calls:
                    collected_len += len(text) + len(reasoning)
                    if isinstance(tool_calls, list):
                        ctx.response_tool_calls.extend(tool_calls)
                    yield StreamDelta(
                        content=text,
                        reasoning_content=reasoning,
                        tool_calls=tool_calls if isinstance(tool_calls, list) else None,
                        finish_reason=fin,
                    )

    if ctx.completion_tokens == 0:
        ctx.completion_tokens = max(1, collected_len // 2)


_NON_RETRYABLE_UPSTREAM_CODES = {400, 404, 413, 415, 422}


def _restore_tool_calls_pii(ctx: PluginContext, tool_calls: list[dict[str, Any]] | None) -> list[dict[str, Any]] | None:
    if not tool_calls or not ctx.pii_map:
        return tool_calls
    out: list[dict[str, Any]] = []
    for tc in tool_calls:
        tc_copy = dict(tc)
        fn = tc_copy.get("function")
        if isinstance(fn, dict):
            fn_copy = dict(fn)
            args = fn_copy.get("arguments")
            if isinstance(args, str) and args:
                restored = args
                for ph, orig in ctx.pii_map.items():
                    restored = restored.replace(ph, orig)
                fn_copy["arguments"] = restored
            tc_copy["function"] = fn_copy
        out.append(tc_copy)
    return out


async def execute_non_stream_with_fallback(ctx: PluginContext) -> str:
    if ctx.short_circuit_text is not None:
        ctx.ttft_ms = max(1, int((time.monotonic() - ctx.started_at) * 1000))
        ctx.raw_response_text = ctx.short_circuit_text
        restored = plugin_manager.run_on_stream_chunk(ctx, ctx.short_circuit_text, channel="content")
        restored += plugin_manager.flush_stream_chunks(ctx, channel="content")
        ctx.response_text = restored
        return ctx.response_text

    candidates = ctx.route_candidates or ([ctx.selected_candidate] if ctx.selected_candidate else [])
    last_error: Exception | None = None

    for idx, cand in enumerate(candidates):
        ctx.selected_candidate = cand
        bk = breaker_key_for_api_key(cand.provider.name, cand.key_label)
        t_start = time.monotonic()
        try:
            if ctx.simulate_429 and idx == 0 and len(candidates) > 1:
                raise UpstreamError(429, "Simulated 429 Too Many Requests", cand.display_target)

            raw_text, p_tok, c_tok = await _call_single_candidate_non_stream(cand, ctx)
            ctx.ttft_ms = max(1, int((time.monotonic() - t_start) * 1000))
            ctx.prompt_tokens = p_tok
            ctx.completion_tokens = c_tok
            ctx.raw_response_text = raw_text

            restored = ""
            if raw_text:
                restored = plugin_manager.run_on_stream_chunk(ctx, raw_text, channel="content")
                restored += plugin_manager.flush_stream_chunks(ctx, channel="content")
            if ctx.response_reasoning:
                r_txt = plugin_manager.run_on_stream_chunk(ctx, ctx.response_reasoning, channel="reasoning")
                r_txt += plugin_manager.flush_stream_chunks(ctx, channel="reasoning")
                ctx.response_reasoning = r_txt
            if ctx.response_tool_calls:
                ctx.response_tool_calls = _restore_tool_calls_pii(ctx, ctx.response_tool_calls) or []

            ctx.response_text = restored
            circuit_breakers.record_success(bk)
            return restored
        except Exception as exc:
            last_error = exc
            # Client 4xx errors (e.g. 400 invalid params) must NOT trip circuit breaker or retry backup keys
            if isinstance(exc, UpstreamError) and exc.status_code in _NON_RETRYABLE_UPSTREAM_CODES:
                await plugin_manager.run_on_error(ctx, exc)
                raise

            state = circuit_breakers.record_failure(bk)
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
                    (time.monotonic() - t_start) * 1000,
                )
                continue
            await plugin_manager.run_on_error(ctx, exc)
            err_status = exc.status_code if isinstance(exc, UpstreamError) else 502
            raise UpstreamError(err_status, f"所有候选 Key/供应商均失败，最后错误: {last_error}", cand.display_target) from exc

    raise UpstreamError(503, "无可用供应商或 API Key", "none")


async def execute_stream_with_fallback(ctx: PluginContext) -> AsyncGenerator[StreamDelta, None]:
    if ctx.short_circuit_text is not None:
        ctx.ttft_ms = max(1, int((time.monotonic() - ctx.started_at) * 1000))
        ctx.raw_response_text = ctx.short_circuit_text
        restored = plugin_manager.run_on_stream_chunk(ctx, ctx.short_circuit_text, channel="content")
        restored += plugin_manager.flush_stream_chunks(ctx, channel="content")
        ctx.response_text = restored
        yield StreamDelta(content=restored)
        return

    candidates = ctx.route_candidates or ([ctx.selected_candidate] if ctx.selected_candidate else [])
    last_error: Exception | None = None

    for idx, cand in enumerate(candidates):
        ctx.selected_candidate = cand
        bk = breaker_key_for_api_key(cand.provider.name, cand.key_label)
        t_start = time.monotonic()
        emitted_any = False
        raw_text_buf: list[str] = []
        text_buf: list[str] = []
        reason_buf: list[str] = []
        try:
            if ctx.simulate_429 and idx == 0 and len(candidates) > 1:
                raise UpstreamError(429, "Simulated 429 Too Many Requests", cand.display_target)

            async for raw_delta in _stream_single_candidate(cand, ctx):
                if not emitted_any:
                    ctx.ttft_ms = max(1, int((time.monotonic() - t_start) * 1000))
                    emitted_any = True
                if raw_delta.content:
                    raw_text_buf.append(raw_delta.content)
                content = (
                    plugin_manager.run_on_stream_chunk(ctx, raw_delta.content, channel="content")
                    if raw_delta.content
                    else ""
                )
                reasoning = (
                    plugin_manager.run_on_stream_chunk(ctx, raw_delta.reasoning_content, channel="reasoning")
                    if raw_delta.reasoning_content
                    else ""
                )
                restored_tools = _restore_tool_calls_pii(ctx, raw_delta.tool_calls)
                if content:
                    text_buf.append(content)
                if reasoning:
                    reason_buf.append(reasoning)
                if content or reasoning or restored_tools or raw_delta.finish_reason:
                    yield StreamDelta(
                        content=content,
                        reasoning_content=reasoning,
                        tool_calls=restored_tools,
                        finish_reason=raw_delta.finish_reason,
                    )

            # Flush any trailing buffered characters (e.g. incomplete '[' prefix) at stream end
            tail_content = plugin_manager.flush_stream_chunks(ctx, channel="content")
            tail_reasoning = plugin_manager.flush_stream_chunks(ctx, channel="reasoning")
            if tail_content:
                text_buf.append(tail_content)
            if tail_reasoning:
                reason_buf.append(tail_reasoning)
            if tail_content or tail_reasoning:
                yield StreamDelta(content=tail_content, reasoning_content=tail_reasoning)

            ctx.raw_response_text = "".join(raw_text_buf)
            ctx.response_text = "".join(text_buf)
            ctx.response_reasoning = "".join(reason_buf)
            if ctx.response_tool_calls:
                ctx.response_tool_calls = _restore_tool_calls_pii(ctx, ctx.response_tool_calls) or []
            circuit_breakers.record_success(bk)
            return
        except Exception as exc:
            last_error = exc
            ctx.pii_stream_buffers.clear()
            if isinstance(exc, UpstreamError) and exc.status_code in _NON_RETRYABLE_UPSTREAM_CODES:
                await plugin_manager.run_on_error(ctx, exc)
                raise

            state = circuit_breakers.record_failure(bk)
            if state == "OPEN":
                alert_dispatcher.fire_and_forget(
                    event="circuit_open",
                    dedupe_key=bk,
                    severity="critical",
                    title=f"上游 API Key 触发熔断：{cand.display_target}",
                    detail=f"最近错误：{exc}",
                )
            if not emitted_any and idx + 1 < len(candidates):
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
                    (time.monotonic() - t_start) * 1000,
                )
                continue
            await plugin_manager.run_on_error(ctx, exc)
            err_status = exc.status_code if isinstance(exc, UpstreamError) else 502
            raise UpstreamError(err_status, f"流式转发失败: {last_error}", cand.display_target) from exc
