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
    ]

    async def before_request(self, ctx: PluginContext, config: dict[str, Any]) -> str | None:
        if ctx.db is None:
            raise PluginBlockError(500, "db_unavailable", "数据库会话不可用", self.name)

        circuit_breakers.fail_threshold = int(config.get("circuit_fail_threshold", 3))
        circuit_breakers.cooldown_seconds = int(config.get("cooldown_seconds", 30))

        result = await ctx.db.execute(
            select(ProviderModel)
            .join(Provider, ProviderModel.provider_id == Provider.id)
            .options(
                selectinload(ProviderModel.provider).selectinload(Provider.api_keys),
                selectinload(ProviderModel.bound_key),
            )
            .where(
                ProviderModel.model_name == ctx.logical_model,
                ProviderModel.enabled.is_(True),
                Provider.enabled.is_(True),
            )
            .order_by(ProviderModel.priority, ProviderModel.id)
        )
        matched_models = list(result.scalars().all())
        if not matched_models:
            raise PluginBlockError(
                404,
                "model_not_found",
                f"「模型管理」中没有找到已启用的模型「{ctx.logical_model}」（或其归属供应商已停用）",
                self.name,
            )

        real_candidates: list[RouteCandidate] = []
        mock_candidates: list[RouteCandidate] = []
        skipped_reasons: list[str] = []
        missing_key_providers: list[str] = []

        for pm in matched_models:
            # Free quota exhausted stop guard (like Aliyun Bailian)
            if pm.stop_on_free_exhausted and pm.free_quota_tokens > 0 and pm.used_free_tokens >= pm.free_quota_tokens:
                skipped_reasons.append(f"{pm.provider.name}::{pm.model_name}(免费额度已用完即停)")
                continue

            prov = pm.provider
            adapter = provider_registry.get(prov.adapter_type)
            bucket = mock_candidates if prov.adapter_type == "mock" else real_candidates

            # Keyless provider (e.g. Ollama with no API keys)
            if not adapter.preset.requires_api_key and not prov.api_keys:
                bk = breaker_key_for_api_key(prov.name, "免Key")
                if circuit_breakers.is_available(bk):
                    bucket.append(RouteCandidate(prov, pm, None, "bound"))
                else:
                    skipped_reasons.append(bk)
                continue

            # Deterministic priority order of ready keys in this provider (NO random load-balancing)
            ready_keys = sorted(
                [k for k in prov.api_keys if k.enabled and adapter.is_key_ready(prov, k)],
                key=lambda k: (k.priority, k.id),
            )
            if not ready_keys:
                missing_key_providers.append(prov.name)
                continue

            # Primary key: explicitly bound key, or highest-priority key if unbound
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
                    bucket.append(RouteCandidate(prov, pm, primary_key, "bound"))
                else:
                    skipped_reasons.append(f"{bk}(已熔断)")

            # Backup keys for failover ONLY (deterministic priority order)
            if pm.fallback_to_backup_keys:
                for backup_k in ready_keys:
                    if primary_key is not None and backup_k.id == primary_key.id:
                        continue
                    bk = breaker_key_for_api_key(prov.name, backup_k.label)
                    if circuit_breakers.is_available(bk):
                        bucket.append(RouteCandidate(prov, pm, backup_k, "fallback_backup"))
                    else:
                        skipped_reasons.append(f"{bk}(已熔断)")

        candidates = real_candidates if real_candidates else mock_candidates
        if not candidates:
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

        if first.binding_mode == "fallback_backup" or skipped_reasons:
            ctx.fallback_triggered = True
            ctx.add_tag("fallback")
            return (
                f"主 Key 不可用（{', '.join(skipped_reasons)}）→ "
                f"自动切换兜底备 Key：{first.provider.name} / {first.provider_model.upstream_model} [Key: {first.key_label}]"
            )

        return (
            f"命中绑定主 Key：{first.provider.name} / {first.provider_model.upstream_model} "
            f"[Key: {first.key_label}]（兜底备 Key {len(candidates) - 1} 个）"
        )
