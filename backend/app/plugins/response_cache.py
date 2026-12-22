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
    default_fail_mode = "open"
    default_enabled = True
    hooks = ["before_request", "after_response"]
    default_error_code = "response_cache_error"
    default_error_message = "响应缓存读写异常（默认自动放行）"
    default_config = {
        "ttl_seconds": 3600,
        "max_entries": 500,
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
    def _build_key(ctx: PluginContext) -> str:
        tenant_scope = hashlib.sha256((ctx.api_key or "anonymous").encode("utf-8")).hexdigest()[:16]
        payload = {
            "tenant": tenant_scope,
            "model": ctx.logical_model,
            "messages": ctx.messages,
            "tools": ctx.extra_params.get("tools"),
            "response_format": ctx.extra_params.get("response_format"),
            "enable_thinking": ctx.extra_params.get("enable_thinking"),
            "reasoning_effort": ctx.extra_params.get("reasoning_effort"),
        }
        raw = json.dumps(payload, ensure_ascii=False, sort_keys=True)
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()

    async def before_request(self, ctx: PluginContext, config: dict[str, Any]) -> str | None:
        if ctx.simulate_429:
            return "缓存跳过（本次请求开启了 429 降级模拟）"

        cache_key = self._build_key(ctx)
        cached_text = await self._backend.get(cache_key)
        if cached_text is not None:
            ctx.cache_hit = True
            ctx.short_circuit_text = cached_text
            ctx.add_tag("cache")
            return f"缓存命中（HIT · {self._backend.backend_name}）：短路直接返回，跳过上游模型（费用 ¥0）"
        return f"缓存未命中（MISS · {self._backend.backend_name}），继续下游路由转发"

    async def after_response(self, ctx: PluginContext, config: dict[str, Any]) -> str | None:
        if ctx.cache_hit or ctx.status_code != 200 or not ctx.response_text or ctx.response_tool_calls or ctx.response_reasoning:
            return None
        ttl = int(config.get("ttl_seconds", 3600))
        max_entries = int(config.get("max_entries", 500))
        cache_key = self._build_key(ctx)
        # Always cache pre-restored text (raw_response_text) so plaintext PII is NEVER stored in cache!
        cache_value = ctx.raw_response_text or ctx.response_text
        count = await self._backend.set(cache_key, cache_value, ttl, max_entries)
        return f"已写入响应缓存（{self._backend.backend_name} · TTL {ttl}s，当前条数 {count}）"
