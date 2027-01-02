from __future__ import annotations

import json
import random
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import selectinload

from app.core.adaptive_router import adaptive_router
from app.core.circuit_breaker import circuit_breakers
from app.core.plugin_engine import BasePlugin, PluginBlockError, PluginContext, RouteCandidate
from app.core.providers import breaker_key_for_api_key, provider_registry
from app.db.models import Provider, ProviderModel, RoutingRule


class RouterFallbackPlugin(BasePlugin):
    name = "router_fallback"
    title = "模型绑定 Key 路由 & 失败兜底切换"
    file_path = "app/plugins/router_fallback.py"
    description = "严格按模型提前绑定的主 API Key 发起调用（不做 Key 负载均衡）；主 Key 失败/429/熔断且开启兜底时，按优先级顺次切换同供应商备 Key 兜底。"
    default_priority = 50
    phase = "pre"
    stage = "route_upstream"
    default_fail_mode = "closed"
    default_enabled = True
    hooks = ["before_request", "on_error"]
    default_error_code = "all_keys_unavailable"
    default_error_message = "当前模型暂无可用上游通道或 API Key，请稍后重试"
    default_config = {
        "circuit_fail_threshold": 3,
        "cooldown_seconds": 30,
        "fallback_chains": ["chat-smart -> chat-fast"],
        "adaptive_routing_enabled": False,
        "adaptive_min_floor_ratio": 0.1,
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
            "key": "adaptive_routing_enabled",
            "label": "启用动态延迟/健康度感知路由 (EWMA)",
            "type": "boolean",
            "description": "当同名模型挂载多个上游供应商时，结合近 5 分钟 EWMA 延迟与错误率动态调整选路权重，变慢或抖动节点自动降权。",
        },
        {
            "key": "adaptive_min_floor_ratio",
            "label": "动态路由最小保底探测比例 (0~0.25)",
            "type": "number",
            "min": 0.0,
            "max": 0.25,
            "step": 0.02,
            "description": "为降权节点保留少量探测流量，待其延迟/成功率恢复后平滑回切。",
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

    @staticmethod
    def _parse_region_set(raw: str | None) -> set[str]:
        if not raw:
            return set()
        return {r.strip().lower() for r in str(raw).replace(";", ",").split(",") if r.strip() and r.strip() != "*"}

    @classmethod
    def _resolve_allowed_regions(cls, ctx: PluginContext) -> tuple[set[str] | None, bool]:
        """Return (effective_allowed_regions_or_None, conflict_empty).
        Combines VirtualKey.allowed_regions and request header X-OmniGate-Allowed-Regions."""
        app_regions = cls._parse_region_set(getattr(ctx.key_record, "allowed_regions", "") if ctx.key_record else "")
        req_regions = cls._parse_region_set(ctx.extra_params.get("_allowed_regions"))
        if app_regions and req_regions:
            inter = app_regions & req_regions
            return (inter, True) if not inter else (inter, False)
        if app_regions:
            return app_regions, False
        if req_regions:
            return req_regions, False
        return None, False

    @staticmethod
    def _weighted_order_by_priority(keys: list[Any]) -> list[Any]:
        """Order keys by ascending priority; within same priority tier, apply weighted random selection (R6)."""
        tiers: dict[int, list[Any]] = {}
        for k in keys:
            tiers.setdefault(int(getattr(k, "priority", 1) or 1), []).append(k)
        ordered: list[Any] = []
        for prio in sorted(tiers.keys()):
            tier = list(tiers[prio])
            if len(tier) <= 1:
                ordered.extend(tier)
                continue
            pool = list(tier)
            while pool:
                weights = [max(1, int(getattr(x, "weight", 1) or 1)) for x in pool]
                picked = random.choices(pool, weights=weights, k=1)[0]
                ordered.append(picked)
                pool.remove(picked)
        return ordered

    async def _collect_candidates_for_model(
        self,
        ctx: PluginContext,
        model_name: str,
        *,
        is_cross_model_fallback: bool = False,
        adaptive_enabled: bool = False,
        adaptive_floor: float = 0.1,
        allowed_regions: set[str] | None = None,
    ) -> tuple[list[RouteCandidate], list[str], list[str], list[str]]:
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
            return [], [], [], []

        real_candidates: list[RouteCandidate] = []
        mock_candidates: list[RouteCandidate] = []
        skipped_reasons: list[str] = []
        missing_key_providers: list[str] = []
        region_blocked_reasons: list[str] = []

        for pm in matched_models:
            prov = pm.provider
            if allowed_regions is not None:
                prov_region = (getattr(prov, "region_tag", "") or "").strip().lower()
                if not prov_region or prov_region not in allowed_regions:
                    region_blocked_reasons.append(
                        f"{prov.name}(区域:{prov_region or '未标注'}∉{','.join(sorted(allowed_regions))})"
                    )
                    continue

            if (
                not getattr(pm, "is_always_free", False)
                and pm.stop_on_free_exhausted
                and pm.free_quota_tokens > 0
                and pm.used_free_tokens >= pm.free_quota_tokens
            ):
                skipped_reasons.append(f"{pm.provider.name}::{pm.model_name}(免费额度已用完即停)")
                continue

            adapter = provider_registry.get(prov.adapter_type)
            bucket = mock_candidates if prov.adapter_type == "mock" else real_candidates

            if not adapter.preset.requires_api_key and not prov.api_keys:
                bk = breaker_key_for_api_key(prov.name, "免Key")
                if circuit_breakers.can_select(bk, probe_timeout_sec=prov.timeout_sec):
                    mode = "fallback_model" if is_cross_model_fallback else "bound"
                    bucket.append(RouteCandidate(prov, pm, None, mode))
                else:
                    skipped_reasons.append(bk)
                continue

            raw_ready_keys = [k for k in prov.api_keys if k.enabled and adapter.is_key_ready(prov, k)]
            if not raw_ready_keys:
                missing_key_providers.append(prov.name)
                continue

            if pm.bound_key_id is not None:
                ready_keys = self._weighted_order_by_priority(raw_ready_keys)
                primary_key = next((k for k in ready_keys if k.id == pm.bound_key_id), None)
                if primary_key is None:
                    skipped_reasons.append(f"{prov.name}::绑定Key不可用")
                else:
                    bk = breaker_key_for_api_key(prov.name, primary_key.label)
                    if circuit_breakers.can_select(bk, probe_timeout_sec=prov.timeout_sec):
                        mode = "fallback_model" if is_cross_model_fallback else "bound"
                        bucket.append(RouteCandidate(prov, pm, primary_key, mode))
                    else:
                        skipped_reasons.append(f"{bk}(已熔断)")

                if pm.fallback_to_backup_keys:
                    for backup_k in ready_keys:
                        if primary_key is not None and backup_k.id == primary_key.id:
                            continue
                        bk = breaker_key_for_api_key(prov.name, backup_k.label)
                        if circuit_breakers.can_select(bk, probe_timeout_sec=prov.timeout_sec):
                            mode = "fallback_model" if is_cross_model_fallback else "fallback_backup"
                            bucket.append(RouteCandidate(prov, pm, backup_k, mode))
                        else:
                            skipped_reasons.append(f"{bk}(已熔断)")
            else:
                # B10: In weighted pool mode (bound_key_id is None), filter OPEN keys BEFORE weighted pick
                selectable_keys = []
                for k in raw_ready_keys:
                    bk = breaker_key_for_api_key(prov.name, k.label)
                    if circuit_breakers.can_select(bk, probe_timeout_sec=prov.timeout_sec):
                        selectable_keys.append(k)
                    else:
                        skipped_reasons.append(f"{bk}(已熔断)")
                if not selectable_keys:
                    continue
                ordered_pool = self._weighted_order_by_priority(selectable_keys)
                primary_key = ordered_pool[0]
                mode = "fallback_model" if is_cross_model_fallback else "bound"
                bucket.append(RouteCandidate(prov, pm, primary_key, mode))
                if pm.fallback_to_backup_keys:
                    for backup_k in ordered_pool[1:]:
                        b_mode = "fallback_model" if is_cross_model_fallback else "fallback_backup"
                        bucket.append(RouteCandidate(prov, pm, backup_k, b_mode))

        chosen = real_candidates if real_candidates else mock_candidates
        # Adaptive EWMA Latency/Health Routing (#1) or Static Canary Weighted Routing
        if not is_cross_model_fallback and len(chosen) >= 2:
            groups: dict[int, list[RouteCandidate]] = {}
            group_weights: dict[int, int] = {}
            for cand in chosen:
                pmid = cand.provider_model.id
                groups.setdefault(pmid, []).append(cand)
                group_weights[pmid] = max(0, int(getattr(cand.provider_model, "traffic_weight", 0) or 0))
            group_ids = list(groups.keys())
            weighted_ids = [pmid for pmid, w in group_weights.items() if w > 0]
            if adaptive_enabled and len(group_ids) >= 2:
                # Z12: Mirror static canary semantics when a single canary node has weight < 100
                effective_weights = dict(group_weights)
                if len(weighted_ids) >= 2:
                    active_ids = weighted_ids
                elif not weighted_ids:
                    active_ids = group_ids
                else:
                    canary_id = weighted_ids[0]
                    canary_w = group_weights[canary_id]
                    if canary_w < 100:
                        primary_standby = next(g for g in group_ids if g != canary_id)
                        active_ids = [primary_standby, canary_id]
                        effective_weights[primary_standby] = max(1, 100 - canary_w)
                        effective_weights[canary_id] = canary_w
                    else:
                        active_ids = [canary_id]
                if len(active_ids) >= 2:
                    picked_id, probs = adaptive_router.pick_primary_group(
                        active_ids, effective_weights, min_floor_ratio=adaptive_floor
                    )
                    reordered = list(groups[picked_id])
                    for pmid, cands in groups.items():
                        if pmid != picked_id:
                            reordered.extend(cands)
                    chosen = reordered
                    ctx.extra_params["_canary_hit_note"] = f"动态延迟路由(概率 {int(probs.get(picked_id, 0) * 100)}%)"
                    ctx.add_tag("adaptive_route")
                elif len(active_ids) == 1:
                    picked_id = active_ids[0]
                    reordered = list(groups[picked_id])
                    for pmid, cands in groups.items():
                        if pmid != picked_id:
                            reordered.extend(cands)
                    chosen = reordered
            elif len(weighted_ids) >= 2:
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
            elif len(weighted_ids) == 1 and len(group_ids) >= 2:
                import random

                canary_id = weighted_ids[0]
                canary_w = group_weights[canary_id]
                primary_standby = next(g for g in group_ids if g != canary_id)
                if canary_w >= 100 or random.random() < (canary_w / 100.0):
                    picked_id = canary_id
                    note_w = min(100, canary_w)
                else:
                    picked_id = primary_standby
                    note_w = max(0, 100 - canary_w)
                reordered = list(groups[picked_id])
                for pmid, cands in groups.items():
                    if pmid != picked_id:
                        reordered.extend(cands)
                chosen = reordered
                ctx.extra_params["_canary_hit_note"] = f"灰度分流(权重 {note_w}/100)"
                ctx.add_tag("canary")

        return chosen, skipped_reasons, missing_key_providers, region_blocked_reasons

    async def _match_routing_rule(self, ctx: PluginContext) -> tuple[str, list[str]] | None:
        """Evaluate active conditional RoutingRule entries by priority -> (rule_name, ordered_model_chain)."""
        assert ctx.db is not None
        rules = (
            await ctx.db.execute(
                select(RoutingRule).where(RoutingRule.enabled.is_(True)).order_by(RoutingRule.priority, RoutingRule.id)
            )
        ).scalars().all()
        if not rules:
            return None

        dept = (getattr(ctx.key_record, "department", "") if ctx.key_record else "") or ""
        app_id = ctx.key_record.id if ctx.key_record else None
        has_tools = bool(ctx.extra_params.get("tools"))
        total_chars = 0
        has_media = False
        for m in ctx.messages:
            c = m.get("content")
            if isinstance(c, str):
                total_chars += len(c)
            elif isinstance(c, list):
                for part in c:
                    if isinstance(part, dict):
                        if part.get("type") in {"text", "input_text"}:
                            total_chars += len(str(part.get("text") or ""))
                        elif part.get("type") in {"image_url", "image", "video_url", "input_audio"}:
                            has_media = True

        orig_model = getattr(ctx, "original_model", "") or ctx.logical_model
        for rule in rules:
            if (
                rule.match_model
                and rule.match_model != "*"
                and rule.match_model != ctx.logical_model
                and rule.match_model != orig_model
            ):
                continue
            if rule.match_department and rule.match_department != dept:
                continue
            if rule.match_app_id is not None and rule.match_app_id != app_id:
                continue
            if rule.min_chars > 0 and total_chars < rule.min_chars:
                continue
            if rule.require_tools and not has_tools:
                continue
            if rule.require_media and not has_media:
                continue
            try:
                chain = [str(x).strip() for x in json.loads(rule.target_models_json or "[]") if str(x).strip()]
            except json.JSONDecodeError:
                chain = []
            allowed_chain = [m for m in chain if self._is_model_allowed_for_app(ctx, m)]
            if allowed_chain:
                return rule.name, allowed_chain
        return None

    @staticmethod
    def _is_model_allowed_for_app(ctx: PluginContext, model_name: str) -> bool:
        vk = ctx.key_record
        if vk is None:
            return True
        grants = list(getattr(vk, "model_grants", None) or [])
        mode = (getattr(vk, "model_access_mode", None) or "all").strip().lower()
        if mode == "restricted":
            return any(g.enabled and g.model_name == model_name for g in grants)
        legacy = [m.strip() for m in (getattr(vk, "allowed_models", None) or "*").split(",") if m.strip()]
        if legacy and "*" not in legacy:
            return (model_name in legacy) or any(g.enabled and g.model_name == model_name for g in grants)
        return True

    async def before_request(self, ctx: PluginContext, config: dict[str, Any]) -> str | None:
        if ctx.db is None:
            raise PluginBlockError(500, "db_unavailable", "数据库会话不可用", self.name)

        if not ctx.extra_params.get("_is_dry_run"):
            circuit_breakers.fail_threshold = max(1, int(config.get("circuit_fail_threshold") or 3))
            circuit_breakers.cooldown_seconds = max(5, int(config.get("cooldown_seconds") or 30))

        # Check conditional RoutingRule builder (#3) first (enforcing app model whitelist).
        # Never override a budget soft-cap downgrade, context_guard large-window reroute, or embeddings call.
        matched_rule = (
            None
            if ("budget_downgrade" in ctx.tags or "context_reroute" in ctx.tags or "embeddings" in ctx.tags)
            else await self._match_routing_rule(ctx)
        )
        rule_name = ""
        target_primary_model = ctx.logical_model
        rule_fallbacks: list[str] = []
        if matched_rule is not None:
            cand_rule_name, allowed_chain = matched_rule
            if allowed_chain:
                rule_name = cand_rule_name
                target_primary_model = allowed_chain[0]
                rule_fallbacks = allowed_chain[1:]
                ctx.logical_model = target_primary_model
                if ctx.key_record is not None:
                    grants = list(getattr(ctx.key_record, "model_grants", None) or [])
                    ctx.model_grant = next((g for g in grants if g.enabled and g.model_name == target_primary_model), None)
                from app.plugins import rate_limit_plugin

                await rate_limit_plugin.enforce_rerouted_model_limit(ctx)
                ctx.add_tag("rule_route")

        allowed_regions, region_conflict = self._resolve_allowed_regions(ctx)
        if region_conflict:
            raise PluginBlockError(
                403,
                "region_compliance_blocked",
                "数据出境合规拦截：请求头要求的区域与当前应用允许的区域白名单无交集",
                self.name,
            )

        primary_candidates, skipped_reasons, missing_key_providers, region_blocked = await self._collect_candidates_for_model(
            ctx,
            target_primary_model,
            is_cross_model_fallback=False,
            adaptive_enabled=bool(config.get("adaptive_routing_enabled", False)),
            adaptive_floor=float(config.get("adaptive_min_floor_ratio", 0.1) or 0.1),
            allowed_regions=allowed_regions,
        )

        # Cross-model fallback chain candidates (Rule chain + global fallback_chains, filtered by app grants)
        fallback_models = list(rule_fallbacks)
        for fb in self._parse_fallback_models(target_primary_model, config.get("fallback_chains")):
            if fb not in fallback_models and fb != target_primary_model and self._is_model_allowed_for_app(ctx, fb):
                fallback_models.append(fb)
        cross_candidates: list[RouteCandidate] = []
        for fb_model in fallback_models:
            fb_cands, fb_skipped, _, fb_reg_blocked = await self._collect_candidates_for_model(
                ctx, fb_model, is_cross_model_fallback=True, allowed_regions=allowed_regions
            )
            cross_candidates.extend(fb_cands)
            if not fb_cands and fb_skipped:
                skipped_reasons.extend(fb_skipped)
            if not fb_cands and fb_reg_blocked:
                region_blocked.extend(fb_reg_blocked)

        candidates = primary_candidates + cross_candidates
        if not candidates:
            if region_blocked and not skipped_reasons and not missing_key_providers:
                raise PluginBlockError(
                    403,
                    "region_compliance_blocked",
                    f"数据合规区域拦截：模型 {ctx.logical_model} 无满足区域白名单的上游供应商（{', '.join(region_blocked)}）",
                    self.name,
                )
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

        if allowed_regions is not None:
            ctx.add_tag(f"region:{getattr(candidates[0].provider, 'region_tag', '') or 'compliant'}")

        ctx.route_candidates = candidates
        ctx.selected_candidate = candidates[0]
        first = candidates[0]

        # Attach shadow target metadata if sampled
        if (
            bool(config.get("shadow_enabled", False))
            and not ctx.extra_params.get("_is_shadow")
            and not ctx.extra_params.get("_skip_shadow")
        ):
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

        if first.binding_mode == "fallback_backup":
            ctx.fallback_triggered = True
            ctx.add_tag("fallback")
            return (
                f"主 Key 不可用（{', '.join(skipped_reasons)}）→ "
                f"自动切换兜底备 Key：{first.provider.name} / {first.provider_model.upstream_model} [Key: {first.key_label}]"
            )

        fb_note = f"，跨模型备选 {len(cross_candidates)} 个" if cross_candidates else ""
        canary_note = ctx.extra_params.pop("_canary_hit_note", "")
        rule_prefix = f"命中规则「{rule_name}」→ " if rule_name else ""
        prefix = f"{rule_prefix}{canary_note} → " if canary_note else f"{rule_prefix}命中绑定主 Key："
        return (
            f"{prefix}{first.provider.name} / {first.provider_model.upstream_model} "
            f"[Key: {first.key_label}]（兜底备 Key {max(0, len(primary_candidates) - 1)} 个{fb_note}）"
        )
