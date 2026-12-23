from __future__ import annotations

from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import selectinload

from app.core.circuit_breaker import circuit_breakers
from app.core.plugin_engine import BasePlugin, PluginBlockError, PluginContext, RouteCandidate
from app.core.providers import breaker_key_for_api_key, provider_registry
from app.db.models import Provider, ProviderModel


class RouterFallbackPlugin(BasePlugin):
    name = "router_fallback"
    title = "模型绑定 Key 路由 & 失败兜底切换"
    file_path = "app/plugins/router_fallback.py"
    description = "严格按模型提前绑定的主 API Key 发起调用（不做 Key 负载均衡）；主 Key 失败/429/熔断且开启兜底时，按优先级顺次切换同供应商备 Key 兜底。"
    default_priority = 50
    phase = "pre"
    default_fail_mode = "closed"
    default_enabled = True
    hooks = ["before_request", "on_error"]
    default_error_code = "all_keys_unavailable"
    default_error_message = "当前模型暂无可用上游通道或 API Key，请稍后重试"
    default_config = {
        "circuit_fail_threshold": 3,
        "cooldown_seconds": 30,
        "fallback_chains": ["chat-smart -> chat-fast"],
        "shadow_enabled": False,
        "shadow_source_model": "chat-smart",
        "shadow_target_model": "chat-fast",
        "shadow_sample_rate": 0.1,
    }
    config_schema = [
        {
            "key": "circuit_fail_threshold",
            "label": "熔断失败阈值",
            "type": "integer",
            "unit": "次",
            "min": 1,
            "max": 20,
            "step": 1,
            "description": "单个 API Key 连续报错达到该次数后自动熔断，并切换同供应商备 Key 兜底。",
        },
        {
            "key": "cooldown_seconds",
            "label": "熔断冷却时长",
            "type": "integer",
            "unit": "秒",
            "min": 5,
            "max": 600,
            "step": 5,
            "description": "熔断断开后等待该时长进入半开探测状态，探测成功后自动恢复闭合。",
        },
        {
            "key": "fallback_chains",
            "label": "跨模型降级链（每行一条：主模型 -> 备模型1 -> 备模型2）",
            "type": "string_list",
            "description": "当主模型下所有供应商与 API Key 均不可用或报错时，按链顺序自动降级至备选逻辑模型。",
        },
        {
            "key": "shadow_enabled",
            "label": "启用影子流量（Shadow Traffic）",
            "type": "boolean",
            "description": "开启后，按采样比例将主模型请求异步镜像发往候选模型，用于零风险评估低价模型的延迟与质量，不影响主响应。",
        },
        {
            "key": "shadow_source_model",
            "label": "影子流量源模型",
            "type": "string",
            "description": "需要被采样镜像的主逻辑模型名。",
        },
        {
            "key": "shadow_target_model",
            "label": "影子流量目标模型",
            "type": "string",
            "description": "接收异步镜像流量的候选评测模型名。",
        },
        {
            "key": "shadow_sample_rate",
            "label": "影子采样率 (0~1)",
            "type": "number",
            "min": 0.0,
            "max": 1.0,
            "step": 0.05,
            "description": "例如 0.1 表示抽取 10% 的流量做异步镜像，1.0 表示全量镜像。",
        },
    ]

    @staticmethod
    def _parse_fallback_models(logical_model: str, raw_chains: Any) -> list[str]:
        if not isinstance(raw_chains, list):
            return []
        result: list[str] = []
        for line in raw_chains:
            parts = [p.strip() for p in str(line).split("->") if p.strip()]
            if len(parts) >= 2 and parts[0] == logical_model:
                for target in parts[1:]:
                    if target != logical_model and target not in result:
                        result.append(target)
        return result

    async def _collect_candidates_for_model(
        self,
        ctx: PluginContext,
        model_name: str,
        *,
        is_cross_model_fallback: bool = False,
    ) -> tuple[list[RouteCandidate], list[str], list[str]]:
        assert ctx.db is not None
        result = await ctx.db.execute(
            select(ProviderModel)
            .join(Provider, ProviderModel.provider_id == Provider.id)
            .options(
                selectinload(ProviderModel.provider).selectinload(Provider.api_keys),
                selectinload(ProviderModel.bound_key),
            )
            .where(
                ProviderModel.model_name == model_name,
                ProviderModel.enabled.is_(True),
                Provider.enabled.is_(True),
            )
            .order_by(ProviderModel.priority, ProviderModel.id)
        )
        matched_models = list(result.scalars().all())
        if not matched_models:
            return [], [], []

        real_candidates: list[RouteCandidate] = []
        mock_candidates: list[RouteCandidate] = []
        skipped_reasons: list[str] = []
        missing_key_providers: list[str] = []

        for pm in matched_models:
            if pm.stop_on_free_exhausted and pm.free_quota_tokens > 0 and pm.used_free_tokens >= pm.free_quota_tokens:
                skipped_reasons.append(f"{pm.provider.name}::{pm.model_name}(免费额度已用完即停)")
                continue

            prov = pm.provider
            adapter = provider_registry.get(prov.adapter_type)
            bucket = mock_candidates if prov.adapter_type == "mock" else real_candidates

            if not adapter.preset.requires_api_key and not prov.api_keys:
                bk = breaker_key_for_api_key(prov.name, "免Key")
                if circuit_breakers.is_available(bk):
                    mode = "fallback_model" if is_cross_model_fallback else "bound"
                    bucket.append(RouteCandidate(prov, pm, None, mode))
                else:
                    skipped_reasons.append(bk)
                continue

            ready_keys = sorted(
                [k for k in prov.api_keys if k.enabled and adapter.is_key_ready(prov, k)],
                key=lambda k: (k.priority, k.id),
            )
            if not ready_keys:
                missing_key_providers.append(prov.name)
                continue

            primary_key = None
            if pm.bound_key_id is not None:
                primary_key = next((k for k in ready_keys if k.id == pm.bound_key_id), None)
                if primary_key is None:
                    skipped_reasons.append(f"{prov.name}::绑定Key不可用")
            else:
                primary_key = ready_keys[0]

            if primary_key is not None:
                bk = breaker_key_for_api_key(prov.name, primary_key.label)
                if circuit_breakers.is_available(bk):
                    mode = "fallback_model" if is_cross_model_fallback else "bound"
                    bucket.append(RouteCandidate(prov, pm, primary_key, mode))
                else:
                    skipped_reasons.append(f"{bk}(已熔断)")

            if pm.fallback_to_backup_keys:
                for backup_k in ready_keys:
                    if primary_key is not None and backup_k.id == primary_key.id:
                        continue
                    bk = breaker_key_for_api_key(prov.name, backup_k.label)
                    if circuit_breakers.is_available(bk):
                        mode = "fallback_model" if is_cross_model_fallback else "fallback_backup"
                        bucket.append(RouteCandidate(prov, pm, backup_k, mode))
                    else:
                        skipped_reasons.append(f"{bk}(已熔断)")

        chosen = real_candidates if real_candidates else mock_candidates
        # Canary / Weighted Traffic Routing (#1): when >=2 distinct ProviderModel rows share traffic_weight > 0,
        # pick primary model group by weight and keep remaining groups as automatic failover backups.
        if not is_cross_model_fallback and len(chosen) >= 2:
            groups: dict[int, list[RouteCandidate]] = {}
            group_weights: dict[int, int] = {}
            for cand in chosen:
                pmid = cand.provider_model.id
                groups.setdefault(pmid, []).append(cand)
                group_weights[pmid] = max(0, int(getattr(cand.provider_model, "traffic_weight", 0) or 0))
            weighted_ids = [pmid for pmid, w in group_weights.items() if w > 0]
            if len(weighted_ids) >= 2:
                import random

                weights = [group_weights[pmid] for pmid in weighted_ids]
                total_w = sum(weights)
                picked_id = random.choices(weighted_ids, weights=weights, k=1)[0]
                picked_w = group_weights[picked_id]
                reordered = list(groups[picked_id])
                for pmid, cands in groups.items():
                    if pmid != picked_id:
                        reordered.extend(cands)
                chosen = reordered
                ctx.extra_params["_canary_hit_note"] = f"灰度分流(权重 {picked_w}/{total_w})"
                ctx.add_tag("canary")

        return chosen, skipped_reasons, missing_key_providers

    async def before_request(self, ctx: PluginContext, config: dict[str, Any]) -> str | None:
        if ctx.db is None:
            raise PluginBlockError(500, "db_unavailable", "数据库会话不可用", self.name)

        circuit_breakers.fail_threshold = int(config.get("circuit_fail_threshold", 3))
        circuit_breakers.cooldown_seconds = int(config.get("cooldown_seconds", 30))

        primary_candidates, skipped_reasons, missing_key_providers = await self._collect_candidates_for_model(
            ctx, ctx.logical_model, is_cross_model_fallback=False
        )

        # Cross-model fallback chain candidates
        fallback_models = self._parse_fallback_models(ctx.logical_model, config.get("fallback_chains"))
        cross_candidates: list[RouteCandidate] = []
        for fb_model in fallback_models:
            fb_cands, fb_skipped, _ = await self._collect_candidates_for_model(
                ctx, fb_model, is_cross_model_fallback=True
            )
            cross_candidates.extend(fb_cands)
            if not fb_cands and fb_skipped:
                skipped_reasons.extend(fb_skipped)

        candidates = primary_candidates + cross_candidates
        if not candidates:
            if not skipped_reasons and not missing_key_providers:
                raise PluginBlockError(
                    404,
                    "model_not_found",
                    f"「模型管理」中没有找到已启用的模型「{ctx.logical_model}」（或其归属供应商已停用）",
                    self.name,
                )
            if skipped_reasons:
                raise PluginBlockError(
                    503,
                    "all_keys_unavailable",
                    f"模型 {ctx.logical_model} 的绑定主 Key 与兜底备 Key 均不可用（{', '.join(skipped_reasons)}）",
                    self.name,
                )
            raise PluginBlockError(
                503,
                "provider_api_key_missing",
                f"供应商尚未配置有效 API Key（{', '.join(set(missing_key_providers))}）",
                self.name,
            )

        ctx.route_candidates = candidates
        ctx.selected_candidate = candidates[0]
        first = candidates[0]

        # Attach shadow target metadata if sampled
        if bool(config.get("shadow_enabled", False)) and not ctx.extra_params.get("_is_shadow"):
            src = str(config.get("shadow_source_model") or "").strip()
            dst = str(config.get("shadow_target_model") or "").strip()
            rate = max(0.0, min(1.0, float(config.get("shadow_sample_rate", 0.1) or 0.0)))
            if src and dst and src == ctx.logical_model and dst != src and rate > 0:
                import random

                if random.random() <= rate:
                    ctx.extra_params["_shadow_target_model"] = dst

        if first.binding_mode == "fallback_model":
            ctx.fallback_triggered = True
            ctx.add_tag("fallback")
            ctx.add_tag("cross_model_fallback")
            return (
                f"主模型 {ctx.logical_model} 不可用（{', '.join(skipped_reasons)}）→ "
                f"跨模型降级至：{first.provider_model.model_name} ({first.provider.name} [Key: {first.key_label}])"
            )

        if first.binding_mode == "fallback_backup" or skipped_reasons:
            ctx.fallback_triggered = True
            ctx.add_tag("fallback")
            return (
                f"主 Key 不可用（{', '.join(skipped_reasons)}）→ "
                f"自动切换兜底备 Key：{first.provider.name} / {first.provider_model.upstream_model} [Key: {first.key_label}]"
            )

        fb_note = f"，跨模型备选 {len(cross_candidates)} 个" if cross_candidates else ""
        canary_note = ctx.extra_params.pop("_canary_hit_note", "")
        prefix = f"{canary_note} → " if canary_note else "命中绑定主 Key："
        return (
            f"{prefix}{first.provider.name} / {first.provider_model.upstream_model} "
            f"[Key: {first.key_label}]（兜底备 Key {max(0, len(primary_candidates) - 1)} 个{fb_note}）"
        )
