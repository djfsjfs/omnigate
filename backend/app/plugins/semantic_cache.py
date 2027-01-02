from __future__ import annotations

from collections import Counter
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
import hashlib
import logging
import math
import re
import time
from typing import Any

import httpx
from sqlalchemy import select
from sqlalchemy.orm import selectinload

from app.core.http_client import get_http_client
from app.core.plugin_engine import BasePlugin, PluginContext
from app.core.providers import provider_registry
from app.core.security import decrypt_secret, validate_upstream_base_url_async
from app.db.models import Provider, ProviderModel

logger = logging.getLogger("omnigate.semantic_cache")

_WORD_RE = re.compile(r"[a-z0-9_]+")
_CJK_RE = re.compile(r"[\u4e00-\u9fff]+")

EmbedderFn = Callable[[str, str], Awaitable[list[float] | None]]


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
    if len(v1) > len(v2):
        v1, v2 = v2, v1
    dot = sum(val * v2.get(k, 0.0) for k, val in v1.items())
    return dot / (n1 * n2)


def _dense_norm(vec: list[float]) -> float:
    return math.sqrt(sum(x * x for x in vec))


def _dense_cosine_similarity(v1: list[float], n1: float, v2: list[float], n2: float) -> float:
    if n1 <= 0.0 or n2 <= 0.0 or len(v1) != len(v2) or not v1:
        return 0.0
    dot = sum(a * b for a, b in zip(v1, v2))
    return dot / (n1 * n2)


@dataclass
class SemanticCacheEntry:
    tenant: str
    model: str
    vector: dict[str, float]
    norm: float
    text: str
    expires_at: float
    dense_vector: list[float] = field(default_factory=list)
    dense_norm: float = 0.0
    embedding_model: str = ""


class SemanticCachePlugin(BasePlugin):
    name = "semantic_cache"
    title = "语义相似缓存（近似问法秒回）"
    file_path = "app/plugins/semantic_cache.py"
    description = "当精确缓存未命中时，支持轻量双语稀疏向量或真实上游 Embedding 稠密向量余弦相似度检索；语义等价提问直接短路返回（¥0 成本），租户严格隔离且永不落盘明文隐私。"
    default_priority = 42
    phase = "pre"
    stage = "cache"
    default_fail_mode = "open"
    default_enabled = False
    hooks = ["before_request", "after_response"]
    default_error_code = "semantic_cache_error"
    default_error_message = "语义缓存检索异常（默认自动放行）"
    default_config = {
        "similarity_threshold": 0.78,
        "ttl_seconds": 3600,
        "max_entries": 300,
        "embedding_mode": "lexical",  # lexical | embedding | hybrid
        "embedding_model": "",
    }
    config_schema = [
        {
            "key": "embedding_mode",
            "label": "向量化模式",
            "type": "select",
            "options": [
                {"value": "lexical", "label": "轻量词面稀疏向量（零依赖、亚毫秒）"},
                {"value": "embedding", "label": "真实 Embedding 稠密向量（高精度语义）"},
                {"value": "hybrid", "label": "混合模式（优先 Embedding，失败自动回落稀疏向量）"},
            ],
            "description": "选择语义缓存的文本向量化方式；开启 embedding/hybrid 需配置下方 Embedding 模型名。",
        },
        {
            "key": "embedding_model",
            "label": "Embedding 逻辑模型名",
            "type": "string",
            "description": "网关内已配置的 Embedding 逻辑模型名（如 text-embedding-3-small / text-embedding-v3）。",
        },
        {
            "key": "similarity_threshold",
            "label": "语义命中相似度阈值",
            "type": "number",
            "min": 0.5,
            "max": 0.99,
            "step": 0.02,
            "description": "余弦相似度达到该阈值即视为语义等价并命中缓存（推荐 0.78~0.92，越高越严格）。",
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
        self._custom_embedder: EmbedderFn | None = None

    def set_embedder(self, fn: EmbedderFn | None) -> None:
        """Optional hook to inject a custom async embedding provider (also used in tests)."""
        self._custom_embedder = fn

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

    async def _compute_dense_embedding(
        self,
        ctx: PluginContext,
        embedding_model: str,
        query: str,
    ) -> tuple[list[float], float]:
        if not query:
            return [], 0.0
        if self._custom_embedder is not None:
            try:
                vec = await self._custom_embedder(embedding_model, query)
                if isinstance(vec, list) and vec:
                    floats = [float(x) for x in vec]
                    return floats, _dense_norm(floats)
            except Exception as exc:
                logger.warning("[OmniGate SemanticCache] custom embedder failed: %s", exc)
            return [], 0.0

        if not embedding_model or ctx.db is None:
            return [], 0.0

        try:
            from app.plugins.router_fallback import RouterFallbackPlugin

            allowed_regions, region_conflict = RouterFallbackPlugin._resolve_allowed_regions(ctx)
            if region_conflict:
                return [], 0.0

            candidates = (
                await ctx.db.execute(
                    select(ProviderModel)
                    .join(Provider, ProviderModel.provider_id == Provider.id)
                    .options(
                        selectinload(ProviderModel.provider).selectinload(Provider.api_keys),
                        selectinload(ProviderModel.bound_key),
                    )
                    .where(
                        Provider.enabled.is_(True),
                        ProviderModel.enabled.is_(True),
                        ProviderModel.model_name == embedding_model,
                    )
                    .order_by(ProviderModel.priority, ProviderModel.id)
                )
            ).scalars().all()

            pm: ProviderModel | None = None
            for cand_pm in candidates:
                if cand_pm.provider is None:
                    continue
                if allowed_regions:
                    prov_region = (getattr(cand_pm.provider, "region", "") or "global").strip().lower()
                    if prov_region not in allowed_regions:
                        continue
                pm = cand_pm
                break

            if pm is None or pm.provider is None:
                return [], 0.0

            prov = pm.provider
            adapter = provider_registry.get(prov.adapter_type)
            if adapter.is_mock_mode(prov):
                # Deterministic 32-dim bag-of-ngrams projection for zero-dependency Mock embedding tests
                sparse, _ = _text_to_vector(query)
                dims = [0.0] * 32
                for feat, w in sparse.items():
                    h = int(hashlib.md5(feat.encode("utf-8")).hexdigest()[:8], 16)
                    dims[h % 32] += w * (1.0 if (h & 1) == 0 else -1.0)
                return dims, _dense_norm(dims)

            key_rec = pm.bound_key
            bound_ready = bool(key_rec is not None and key_rec.enabled and decrypt_secret(key_rec.api_key).strip())
            if not bound_ready:
                if getattr(pm, "bound_key_id", None) and not bool(getattr(pm, "fallback_to_backup_keys", True)):
                    return [], 0.0
                key_rec = None
                for k in (prov.api_keys or []):
                    if not k.enabled or not decrypt_secret(k.api_key).strip():
                        continue
                    if (
                        bool(getattr(pm, "stop_on_free_exhausted", False))
                        and int(getattr(k, "free_quota_tokens", 0) or 0) > 0
                        and int(getattr(k, "used_free_tokens", 0) or 0) >= int(getattr(k, "free_quota_tokens", 0) or 0)
                    ):
                        continue
                    key_rec = k
                    break
            elif (
                bool(getattr(pm, "stop_on_free_exhausted", False))
                and int(getattr(key_rec, "free_quota_tokens", 0) or 0) > 0
                and int(getattr(key_rec, "used_free_tokens", 0) or 0) >= int(getattr(key_rec, "free_quota_tokens", 0) or 0)
            ):
                if not bool(getattr(pm, "fallback_to_backup_keys", True)):
                    return [], 0.0
                key_rec = next(
                    (
                        k
                        for k in (prov.api_keys or [])
                        if k.id != key_rec.id
                        and k.enabled
                        and decrypt_secret(k.api_key).strip()
                        and not (
                            int(getattr(k, "free_quota_tokens", 0) or 0) > 0
                            and int(getattr(k, "used_free_tokens", 0) or 0) >= int(getattr(k, "free_quota_tokens", 0) or 0)
                        )
                    ),
                    None,
                )
            api_secret = decrypt_secret(key_rec.api_key).strip() if key_rec else ""
            if adapter.preset.requires_api_key and not api_secret:
                return [], 0.0

            url = adapter.resolve_endpoint(
                prov,
                "embeddings",
                pm.upstream_model,
                model_override=getattr(pm, "upstream_endpoint_override", "") or "",
            )
            await validate_upstream_base_url_async(url, prov.adapter_type)
            headers = adapter.build_headers(prov, api_secret)
            resp = await get_http_client().post(
                url,
                headers=headers,
                json={"model": pm.upstream_model, "input": query[:4000]},
                timeout=httpx.Timeout(min(8.0, float(prov.timeout_sec or 15))),
            )
            if resp.status_code >= 400:
                return [], 0.0
            data = resp.json()
            emb_list = (data.get("data") or []) if isinstance(data, dict) else []
            if emb_list and isinstance(emb_list[0], dict) and isinstance(emb_list[0].get("embedding"), list):
                floats = [float(x) for x in emb_list[0]["embedding"]]
                return floats, _dense_norm(floats)
        except Exception as exc:
            logger.warning("[OmniGate SemanticCache] embedding fetch failed (%s): %s", embedding_model, exc)
        return [], 0.0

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
        if not query:
            return None

        mode = str(config.get("embedding_mode") or "lexical").strip().lower()
        emb_model = str(config.get("embedding_model") or "").strip()

        dense_vec: list[float] = []
        dense_n: float = 0.0
        if mode in {"embedding", "hybrid"}:
            dense_vec, dense_n = await self._compute_dense_embedding(ctx, emb_model, query)
            if dense_vec:
                ctx.extra_params["_semantic_dense_vec"] = dense_vec
                ctx.extra_params["_semantic_dense_norm"] = dense_n
                ctx.extra_params["_semantic_embedding_model"] = emb_model

        vec, norm = _text_to_vector(query)
        if not dense_vec and (mode == "embedding" or not vec):
            return None

        region_scope = self._effective_region_scope(ctx)
        if region_scope == "__conflict__":
            return None
        cache_model = f"{ctx.logical_model}@@{region_scope}" if region_scope else ctx.logical_model
        ctx.extra_params["_semantic_cache_model"] = cache_model
        tenant = self._tenant_id(ctx)
        threshold = float(config.get("similarity_threshold", 0.78))
        now = time.monotonic()

        best_score = 0.0
        best_mode = "embedding" if dense_vec else "lexical"
        best_entry: SemanticCacheEntry | None = None
        alive: list[SemanticCacheEntry] = []
        for entry in self._entries:
            if entry.expires_at <= now:
                continue
            alive.append(entry)
            if entry.tenant == tenant and entry.model == cache_model:
                if dense_vec and entry.dense_vector and entry.embedding_model == emb_model:
                    score = _dense_cosine_similarity(dense_vec, dense_n, entry.dense_vector, entry.dense_norm)
                    used_m = "embedding"
                elif mode != "embedding" and vec and entry.vector:
                    score = _cosine_similarity(vec, norm, entry.vector, entry.norm)
                    used_m = "lexical"
                else:
                    score = 0.0
                    used_m = mode
                if score > best_score:
                    best_score = score
                    best_entry = entry
                    best_mode = used_m
        self._entries = alive

        if best_entry is not None and best_score >= threshold:
            ctx.cache_hit = True
            ctx.short_circuit_text = best_entry.text
            ctx.add_tag("cache")
            ctx.add_tag("semantic_cache")
            if best_mode == "embedding":
                ctx.add_tag("embedding_cache")
            return f"语义缓存命中（{best_mode} 相似度 {best_score:.2f} ≥ {threshold:.2f}）：短路返回，跳过上游模型（¥0）"

        return f"语义缓存未命中（{best_mode} 最高相似度 {best_score:.2f} < {threshold:.2f}）"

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
        dense_vec = ctx.extra_params.get("_semantic_dense_vec") or []
        dense_n = float(ctx.extra_params.get("_semantic_dense_norm") or 0.0)
        if not vec and not dense_vec:
            return None

        ttl = max(1, int(config.get("ttl_seconds", 3600) or 3600))
        max_entries = int(config.get("max_entries", 300) or 0)
        if max_entries <= 0:
            return None
        while len(self._entries) >= max_entries:
            self._entries.pop(0)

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
                dense_vector=list(dense_vec) if isinstance(dense_vec, list) else [],
                dense_norm=dense_n,
                embedding_model=str(ctx.extra_params.get("_semantic_embedding_model") or ""),
            )
        )
        kind_tag = "稠密+稀疏" if dense_vec else "稀疏"
        return f"已写入语义缓存（{kind_tag}向量索引，当前条数 {len(self._entries)}）"
