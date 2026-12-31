from __future__ import annotations

import hashlib
import math
import re
import time
from collections import Counter
from dataclasses import dataclass
from typing import Any

from app.core.plugin_engine import BasePlugin, PluginContext

_WORD_RE = re.compile(r"[a-z0-9_]+")
_CJK_RE = re.compile(r"[\u4e00-\u9fff]+")


def _extract_user_query(messages: list[dict[str, Any]]) -> str:
    # Skip multi-turn assistant/tool conversations or unknown roles so unrelated threads never collide
    if any(msg.get("role") not in {"user", "system", "developer"} for msg in messages):
        return ""
    parts: list[str] = []
    for msg in messages:
        content = msg.get("content")
        if isinstance(content, str):
            parts.append(content)
        elif isinstance(content, list):
            for item in content:
                if not isinstance(item, dict):
                    return ""
                itype = item.get("type")
                if itype in {"text", "input_text"} and isinstance(item.get("text"), str):
                    parts.append(item["text"])
                else:
                    # Multimodal blocks (image_url / image / video_url / input_audio) must bypass text-only semantic cache
                    return ""
    return " ".join(parts).strip()


def _text_to_vector(text: str) -> tuple[dict[str, float], float]:
    """
    轻量中英双语稀疏向量化（英文词 + 中文 1/2-gram 特征），零外部模型依赖，
    亚毫秒级计算余弦相似度，支持近似问法语义缓存命中。
    """
    low = text.lower()
    feats: Counter[str] = Counter()

    for w in _WORD_RE.findall(low):
        if len(w) >= 2:
            feats[f"w:{w}"] += 2.0

    for seg in _CJK_RE.findall(low):
        for ch in seg:
            feats[f"c1:{ch}"] += 1.0
        for i in range(len(seg) - 1):
            feats[f"c2:{seg[i : i + 2]}"] += 2.0

    if not feats:
        return {}, 0.0
    norm = math.sqrt(sum(v * v for v in feats.values()))
    return dict(feats), norm


def _cosine_similarity(v1: dict[str, float], n1: float, v2: dict[str, float], n2: float) -> float:
    if n1 <= 0.0 or n2 <= 0.0:
        return 0.0
    # Iterate smaller dict for speed
    if len(v1) > len(v2):
        v1, v2 = v2, v1
    dot = sum(val * v2.get(k, 0.0) for k, val in v1.items())
    return dot / (n1 * n2)


@dataclass
class SemanticCacheEntry:
    tenant: str
    model: str
    vector: dict[str, float]
    norm: float
    text: str
    expires_at: float


class SemanticCachePlugin(BasePlugin):
    name = "semantic_cache"
    title = "语义相似缓存（近似问法秒回）"
    file_path = "app/plugins/semantic_cache.py"
    description = "当精确缓存未命中时，按中英双语特征向量计算余弦相似度；不同表述但语义高度相似的提问直接短路返回（¥0 成本），租户严格隔离且永不落盘明文隐私。"
    default_priority = 42
    phase = "pre"
    default_fail_mode = "open"
    default_enabled = False
    hooks = ["before_request", "after_response"]
    default_error_code = "semantic_cache_error"
    default_error_message = "语义缓存检索异常（默认自动放行）"
    default_config = {
        "similarity_threshold": 0.78,
        "ttl_seconds": 3600,
        "max_entries": 300,
    }
    config_schema = [
        {
            "key": "similarity_threshold",
            "label": "语义命中相似度阈值",
            "type": "number",
            "min": 0.5,
            "max": 0.99,
            "step": 0.02,
            "description": "余弦相似度达到该阈值即视为语义等价并命中缓存（推荐 0.78~0.90，越高越严格）。",
        },
        {
            "key": "ttl_seconds",
            "label": "缓存有效期 (TTL)",
            "type": "integer",
            "unit": "秒",
            "min": 30,
            "max": 86400,
            "step": 60,
            "description": "语义缓存条目的存活时间，过期后自动淘汰。",
        },
        {
            "key": "max_entries",
            "label": "最大向量缓存条数",
            "type": "integer",
            "unit": "条",
            "min": 20,
            "max": 10000,
            "step": 50,
            "description": "内存中保留的最大语义缓存记录数量。",
        },
    ]

    def __init__(self) -> None:
        self._entries: list[SemanticCacheEntry] = []

    def clear(self) -> None:
        self._entries.clear()

    @staticmethod
    def _tenant_id(ctx: PluginContext) -> str:
        scope_id = (ctx.key_record.key_value if ctx.key_record is not None else ctx.api_key) or "anonymous"
        return hashlib.sha256(scope_id.encode("utf-8")).hexdigest()[:16]

    @staticmethod
    def _effective_region_scope(ctx: PluginContext) -> str:
        from app.plugins.router_fallback import RouterFallbackPlugin

        regs, conflict = RouterFallbackPlugin._resolve_allowed_regions(ctx)
        if conflict:
            return "__conflict__"
        return ",".join(sorted(regs)) if regs else ""

    async def before_request(self, ctx: PluginContext, config: dict[str, Any]) -> str | None:
        # Z12: Bypass semantic cache when caller explicitly requests thinking/reasoning mode
        thinking_cfg = ctx.extra_params.get("thinking") or ctx.extra_params.get("_anthropic_thinking")
        reasoning_effort = str(ctx.extra_params.get("reasoning_effort") or "").strip().lower()
        wants_reasoning = (
            bool(ctx.extra_params.get("enable_thinking"))
            or (isinstance(thinking_cfg, dict) and str(thinking_cfg.get("type") or "").lower() in {"enabled", "adaptive"})
            or (bool(reasoning_effort) and reasoning_effort not in {"none", "off", "disabled"})
        )
        if (
            ctx.cache_hit
            or ctx.pii_hit
            or ctx.pii_map
            or ctx.extra_params.get("_skip_response_cache")
            or ctx.extra_params.get("_is_shadow")
            or ctx.simulate_429
            or ctx.extra_params.get("tools")
            or ctx.extra_params.get("response_format")
            or wants_reasoning
        ):
            return None

        query = _extract_user_query(ctx.messages)
        vec, norm = _text_to_vector(query)
        if not vec:
            return None

        # Snapshot original requested logical model & effective region scope before router_fallback
        region_scope = self._effective_region_scope(ctx)
        if region_scope == "__conflict__":
            return None
        cache_model = f"{ctx.logical_model}@@{region_scope}" if region_scope else ctx.logical_model
        ctx.extra_params["_semantic_cache_model"] = cache_model
        tenant = self._tenant_id(ctx)
        threshold = float(config.get("similarity_threshold", 0.78))
        now = time.monotonic()

        # Prune expired lazily and search best match within same (tenant, model)
        best_score = 0.0
        best_entry: SemanticCacheEntry | None = None
        alive: list[SemanticCacheEntry] = []
        for entry in self._entries:
            if entry.expires_at <= now:
                continue
            alive.append(entry)
            if entry.tenant == tenant and entry.model == cache_model:
                score = _cosine_similarity(vec, norm, entry.vector, entry.norm)
                if score > best_score:
                    best_score = score
                    best_entry = entry
        self._entries = alive

        if best_entry is not None and best_score >= threshold:
            ctx.cache_hit = True
            ctx.short_circuit_text = best_entry.text
            ctx.add_tag("cache")
            ctx.add_tag("semantic_cache")
            return f"语义缓存命中（相似度 {best_score:.2f} ≥ {threshold:.2f}）：短路返回，跳过上游模型（¥0）"

        return f"语义缓存未命中（最高相似度 {best_score:.2f} < {threshold:.2f}）"

    async def after_response(self, ctx: PluginContext, config: dict[str, Any]) -> str | None:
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
            or ctx.pii_hit
            or ctx.pii_map
            or ctx.simulate_429
            or is_cross_fallback
            or ctx.extra_params.get("_is_shadow")
            or ctx.extra_params.get("_skip_response_cache")
            or ctx.extra_params.get("response_format")
            or ctx.output_guard_hit
            or ctx.status_code != 200
            or not ctx.response_text
            or ctx.response_tool_calls
            or ctx.response_reasoning
            or ctx.extra_params.get("tools")
        ):
            return None

        query = _extract_user_query(ctx.messages)
        vec, norm = _text_to_vector(query)
        if not vec:
            return None

        ttl = max(1, int(config.get("ttl_seconds", 3600) or 3600))
        max_entries = int(config.get("max_entries", 300) or 0)
        if max_entries <= 0:
            return None
        while len(self._entries) >= max_entries:
            self._entries.pop(0)

        # Store pre-restored text so plaintext PII is never cached
        cache_text = ctx.raw_response_text or ctx.response_text
        cache_model = str(ctx.extra_params.get("_semantic_cache_model") or ctx.logical_model)
        self._entries.append(
            SemanticCacheEntry(
                tenant=self._tenant_id(ctx),
                model=cache_model,
                vector=vec,
                norm=norm,
                text=cache_text,
                expires_at=time.monotonic() + ttl,
            )
        )
        return f"已写入语义缓存向量索引（当前条数 {len(self._entries)}）"
