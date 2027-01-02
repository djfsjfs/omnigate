from __future__ import annotations

import hashlib
import json
from typing import Any

from app.core.plugin_engine import BasePlugin, PluginContext
from app.core.storage import CacheBackend, create_cache_backend


class ResponseCachePlugin(BasePlugin):
    name = "response_cache"
    title = "精确响应缓存（命中短路秒回）"
    file_path = "app/plugins/response_cache.py"
    description = "相同提问命中 TTL 缓存时直接短路返回，跳过上游模型调用（0 成本、极速响应）；缓存异常自动 Fail-Open 跳过。"
    default_priority = 40
    phase = "pre"
    stage = "cache"
    default_fail_mode = "open"
    default_enabled = True
    hooks = ["before_request", "after_response"]
    default_error_code = "response_cache_error"
    default_error_message = "响应缓存读写异常（默认自动放行）"
    default_config = {
        "ttl_seconds": 3600,
        "max_entries": 500,
        "cache_reasoning_models": True,
    }
    config_schema = [
        {
            "key": "ttl_seconds",
            "label": "缓存有效期 (TTL)",
            "type": "integer",
            "unit": "秒",
            "min": 10,
            "max": 86400,
            "step": 60,
            "description": "相同模型与消息的响应缓存保留时长，过期后自动失效。",
        },
        {
            "key": "max_entries",
            "label": "最大缓存条目数",
            "type": "integer",
            "unit": "条",
            "min": 10,
            "max": 100000,
            "step": 50,
            "description": "内存中允许缓存的最大响应数量，超出上限时淘汰最早条目。",
        },
        {
            "key": "cache_reasoning_models",
            "label": "缓存深度思考模型响应",
            "type": "boolean",
            "description": "开启后，包含 reasoning_content 的推理模型回复（如 DeepSeek R1/Flash）也会一并缓存正文与思考过程。",
        },
    ]

    def __init__(self, backend: CacheBackend | None = None) -> None:
        self._backend: CacheBackend = backend or create_cache_backend()

    def set_backend(self, backend: CacheBackend) -> None:
        self._backend = backend

    def clear(self) -> None:
        self._backend.clear_sync()

    async def clear_async(self) -> None:
        await self._backend.clear()

    @staticmethod
    def _effective_region_scope(ctx: PluginContext) -> str:
        from app.plugins.router_fallback import RouterFallbackPlugin

        regs, conflict = RouterFallbackPlugin._resolve_allowed_regions(ctx)
        if conflict:
            return "__conflict__"
        if regs:
            return ",".join(sorted(regs))
        return ""

    @staticmethod
    def _build_key(ctx: PluginContext) -> str:
        scope_id = (ctx.key_record.key_value if ctx.key_record is not None else ctx.api_key) or "anonymous"
        tenant_scope = hashlib.sha256(scope_id.encode("utf-8")).hexdigest()[:16]
        # Include all non-internal forwarded extra_params (e.g. extra_body, presence_penalty, n, parallel_tool_calls)
        # plus effective R4 compliance region scope so distinct regions never bleed across cache entries.
        forwarded_extra = {
            k: v
            for k, v in (ctx.extra_params or {}).items()
            if not str(k).startswith("_") and v is not None
        }
        payload = {
            "tenant": tenant_scope,
            "regions": ResponseCachePlugin._effective_region_scope(ctx),
            "model": ctx.logical_model,
            "messages": ctx.messages,
            "temperature": ctx.temperature,
            "max_tokens": ctx.max_tokens,
            "extra": forwarded_extra,
        }
        raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str)
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()

    async def before_request(self, ctx: PluginContext, config: dict[str, Any]) -> str | None:
        if ctx.extra_params.get("_skip_response_cache"):
            return "缓存跳过（非对话接口）"
        if ctx.extra_params.get("_is_shadow"):
            return "缓存跳过（影子流量对比请求）"
        if ctx.simulate_429:
            return "缓存跳过（本次请求开启了 429 降级模拟）"
        if ctx.pii_hit or ctx.pii_map:
            return "缓存跳过（请求包含敏感脱敏占位符，禁止跨请求复用）"

        cache_key = self._build_key(ctx)
        # Snapshot pre-routing cache key so rule-based routing rewrites in router_fallback
        # still hit & populate the same cache key consistently.
        ctx.extra_params["_response_cache_key"] = cache_key
        cached_raw = await self._backend.get(cache_key)
        if cached_raw is not None:
            allow_reasoning = bool(config.get("cache_reasoning_models", True))
            text_val = cached_raw
            reasoning_val = ""
            if cached_raw.startswith('{"__og_v":2,'):
                try:
                    env = json.loads(cached_raw)
                    if isinstance(env, dict) and env.get("__og_v") == 2:
                        text_val = str(env.get("text") or "")
                        reasoning_val = str(env.get("reasoning") or "")
                except json.JSONDecodeError:
                    pass
            if reasoning_val and not allow_reasoning:
                return f"缓存跳过（已关闭推理链缓存 · {self._backend.backend_name}），继续下游路由转发"
            ctx.cache_hit = True
            ctx.response_reasoning = reasoning_val
            ctx.short_circuit_text = text_val
            ctx.add_tag("cache")
            return f"缓存命中（HIT · {self._backend.backend_name}）：短路直接返回，跳过上游模型（费用 ¥0）"
        return f"缓存未命中（MISS · {self._backend.backend_name}），继续下游路由转发"

    async def after_response(self, ctx: PluginContext, config: dict[str, Any]) -> str | None:
        allow_reasoning = bool(config.get("cache_reasoning_models", True))
        cand = ctx.selected_candidate
        is_cross_fallback = (
            "cross_model_fallback" in ctx.tags
            or (
                cand is not None
                and (cand.binding_mode == "fallback_model" or cand.provider_model.model_name != ctx.logical_model)
            )
        )
        if (
            ctx.cache_hit
            or ctx.simulate_429
            or ctx.pii_hit
            or bool(ctx.pii_map)
            or is_cross_fallback
            or ctx.extra_params.get("_skip_response_cache")
            or ctx.extra_params.get("_is_shadow")
            or ctx.output_guard_hit
            or ctx.status_code != 200
            or not ctx.response_text
            or ctx.response_tool_calls
            or (ctx.response_reasoning and not allow_reasoning)
        ):
            return None
        ttl = int(config.get("ttl_seconds", 3600))
        max_entries = int(config.get("max_entries", 500))
        cache_key = str(ctx.extra_params.get("_response_cache_key") or "") or self._build_key(ctx)
        # Always cache pre-restored text AND reasoning so plaintext PII is NEVER stored in cache!
        cache_value = ctx.raw_response_text or ctx.response_text
        raw_reasoning = ctx.raw_response_reasoning if ctx.raw_response_reasoning else ("" if ctx.pii_map else ctx.response_reasoning)
        if raw_reasoning:
            cache_value = json.dumps(
                {"__og_v": 2, "text": cache_value, "reasoning": raw_reasoning},
                ensure_ascii=False,
                separators=(",", ":"),
            )
        count = await self._backend.set(cache_key, cache_value, ttl, max_entries)
        return f"已写入响应缓存（{self._backend.backend_name} · TTL {ttl}s，当前条数 {count}）"
