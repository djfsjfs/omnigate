from __future__ import annotations

from typing import Any

from app.core.plugin_engine import BasePlugin, PluginBlockError, PluginContext


class SmartRouterPlugin(BasePlugin):
    name = "smart_router"
    title = "智能语义路由（高低配模型自动分流）"
    file_path = "app/plugins/smart_router.py"
    description = "当请求指定逻辑模型 auto-route 时，自动根据问题长度、多模态/工具调用及复杂关键词动态分流至快模型或旗舰模型，兼顾效果与成本。"
    default_priority = 15
    phase = "pre"
    stage = "rate_guard"
    default_fail_mode = "open"
    default_enabled = True
    hooks = ["before_request"]
    default_error_code = "smart_router_error"
    default_error_message = "智能路由决策异常（默认自动放行）"
    default_config = {
        "trigger_model": "auto-route",
        "simple_model": "chat-fast",
        "complex_model": "chat-smart",
        "length_threshold": 180,
        "route_tools_to_complex": True,
        "route_thinking_to_complex": True,
        "complex_keywords": [
            "代码",
            "架构",
            "算法",
            "优化",
            "分析",
            "对比",
            "推理",
            "证明",
            "设计",
            "sql",
            "python",
            "debug",
            "refactor",
            "traceback",
        ],
    }
    config_schema = [
        {
            "key": "trigger_model",
            "label": "触发智能路由的虚拟模型名",
            "type": "string",
            "description": "当业务方请求此模型名（默认 auto-route）时触发自动分级路由，其他具体模型名保持原样。",
        },
        {
            "key": "simple_model",
            "label": "简单任务目标模型（低成本/极速）",
            "type": "string",
            "description": "短文本、常规问答等简单任务自动转发到的对外模型名。",
        },
        {
            "key": "complex_model",
            "label": "复杂任务目标模型（旗舰/强推理）",
            "type": "string",
            "description": "长上下文、编码、多模态、工具调用或深度思考任务自动转发到的对外模型名。",
        },
        {
            "key": "length_threshold",
            "label": "复杂文本长度阈值",
            "type": "integer",
            "unit": "字符",
            "min": 20,
            "max": 10000,
            "step": 20,
            "description": "输入消息总字符数超过该阈值时自动升级至复杂模型。",
        },
        {
            "key": "route_tools_to_complex",
            "label": "Tool Calling 自动走复杂模型",
            "type": "boolean",
            "description": "开启后，携带 tools 工具定义的 Agent 请求自动路由至旗舰模型以保障函数调用准确率。",
        },
        {
            "key": "route_thinking_to_complex",
            "label": "深度思考自动走复杂模型",
            "type": "boolean",
            "description": "开启后，携带 enable_thinking / thinking / reasoning_effort 的请求自动路由至旗舰模型。",
        },
        {
            "key": "complex_keywords",
            "label": "复杂意图关键词（每行一个）",
            "type": "string_list",
            "description": "提问包含任意关键词时自动升级到复杂任务目标模型（不区分大小写）。",
        },
    ]

    @staticmethod
    def _inspect_messages(messages: list[dict[str, Any]]) -> tuple[str, bool]:
        parts: list[str] = []
        has_media = False
        for msg in messages:
            content = msg.get("content")
            if isinstance(content, str):
                parts.append(content)
            elif isinstance(content, list):
                for item in content:
                    if not isinstance(item, dict):
                        continue
                    if item.get("type") in {"text", "input_text"} and isinstance(item.get("text"), str):
                        parts.append(item["text"])
                    elif item.get("type") in {"image_url", "image", "video_url", "input_audio"}:
                        has_media = True
        return "\n".join(parts), has_media

    async def before_request(self, ctx: PluginContext, config: dict[str, Any]) -> str | None:
        if "embeddings" in ctx.tags or "budget_downgrade" in ctx.tags:
            return None
        trigger_model = str(config.get("trigger_model") or "auto-route").strip()
        if not trigger_model or ctx.logical_model != trigger_model:
            return None

        simple_model = str(config.get("simple_model") or "chat-fast").strip()
        complex_model = str(config.get("complex_model") or "chat-smart").strip()
        length_threshold = int(config.get("length_threshold", 180) or 180)
        route_tools = bool(config.get("route_tools_to_complex", True))
        route_thinking = bool(config.get("route_thinking_to_complex", True))
        keywords = [str(k).strip().lower() for k in (config.get("complex_keywords") or []) if str(k).strip()]

        full_text, has_media = self._inspect_messages(ctx.messages)
        lower_text = full_text.lower()

        reasons: list[str] = []
        if has_media:
            reasons.append("包含多模态媒体")
        if route_tools and ctx.extra_params.get("tools"):
            reasons.append("携带 Tool Calling")
        thinking_param = ctx.extra_params.get("thinking") or ctx.extra_params.get("_anthropic_thinking")
        thinking_enabled = bool(thinking_param) and not (
            isinstance(thinking_param, dict) and str(thinking_param.get("type") or "").strip().lower() == "disabled"
        )
        effort_raw = str(ctx.extra_params.get("reasoning_effort") or "").strip().lower()
        effort_enabled = bool(effort_raw) and effort_raw not in {"none", "off", "disabled"}
        if route_thinking and (
            ctx.extra_params.get("enable_thinking") is True
            or thinking_enabled
            or effort_enabled
        ):
            reasons.append("开启深度思考")
        if len(full_text) >= length_threshold:
            reasons.append(f"长度 {len(full_text)}≥{length_threshold}")
        if not reasons:
            hit_kw = next((kw for kw in keywords if kw in lower_text), None)
            if hit_kw:
                reasons.append(f"命中复杂词「{hit_kw}」")

        if reasons:
            target = complex_model
            tier = "complex"
            reason_desc = "、".join(reasons)
        else:
            target = simple_model
            tier = "simple"
            reason_desc = f"短文本常规问答（{len(full_text)} 字符）"

        def _is_permitted(model_name: str) -> bool:
            if ctx.key_record is None:
                return True
            access_mode = (getattr(ctx.key_record, "model_access_mode", None) or "all").strip().lower()
            grants = list(getattr(ctx.key_record, "model_grants", None) or [])
            enabled_grant_map = {g.model_name: g for g in grants if g.enabled}
            legacy_allowed = [
                m.strip() for m in (getattr(ctx.key_record, "allowed_models", None) or "*").split(",") if m.strip()
            ]
            if access_mode == "restricted":
                return model_name in enabled_grant_map
            if legacy_allowed and "*" not in legacy_allowed:
                return model_name in legacy_allowed or model_name in enabled_grant_map
            return True

        # Enforce app model grants & legacy allowed_models so auto-route never escalates to an unauthorized model
        if ctx.key_record is not None:
            if not _is_permitted(target):
                alt = simple_model if target == complex_model else complex_model
                if _is_permitted(alt):
                    target = alt
                    tier = "simple" if target == simple_model else "complex"
                    reason_desc = f"{reason_desc}（按应用授权回退至已授权模型 {alt}）"
                else:
                    raise PluginBlockError(
                        403,
                        "model_not_allowed",
                        f"应用「{ctx.key_record.name}」未获得智能路由目标模型「{target}」的访问授权",
                        self.name,
                    )

        # Verify target model actually has at least one healthy, ready, region-compliant candidate before routing to it
        if ctx.db is not None:
            from sqlalchemy import select
            from sqlalchemy.orm import selectinload
            from app.core.circuit_breaker import circuit_breakers
            from app.core.providers import breaker_key_for_api_key, provider_registry
            from app.db.models import Provider, ProviderModel
            from app.plugins.router_fallback import RouterFallbackPlugin

            allowed_regions, region_conflict = RouterFallbackPlugin._resolve_allowed_regions(ctx)

            async def _is_model_available(model_name: str) -> bool:
                if region_conflict:
                    return False
                pms = (
                    await ctx.db.execute(
                        select(ProviderModel)
                        .join(Provider, ProviderModel.provider_id == Provider.id)
                        .options(selectinload(ProviderModel.provider).selectinload(Provider.api_keys))
                        .where(
                            ProviderModel.model_name == model_name,
                            ProviderModel.enabled.is_(True),
                            Provider.enabled.is_(True),
                        )
                    )
                ).scalars().all()
                for pm in pms:
                    prov = pm.provider
                    if allowed_regions is not None:
                        prov_region = (getattr(prov, "region_tag", "") or "").strip().lower()
                        if not prov_region or prov_region not in allowed_regions:
                            continue
                    if (
                        pm.stop_on_free_exhausted
                        and pm.free_quota_tokens > 0
                        and pm.used_free_tokens >= pm.free_quota_tokens
                    ):
                        continue
                    adapter = provider_registry.get(prov.adapter_type)
                    if not adapter.preset.requires_api_key and not prov.api_keys:
                        bk = breaker_key_for_api_key(prov.name, "免Key")
                        if circuit_breakers.can_select(bk, probe_timeout_sec=prov.timeout_sec):
                            return True
                        continue
                    ready_keys = [k for k in prov.api_keys if k.enabled and adapter.is_key_ready(prov, k)]
                    if not ready_keys:
                        continue
                    if pm.bound_key_id is not None and not pm.fallback_to_backup_keys:
                        primary_k = next((k for k in ready_keys if k.id == pm.bound_key_id), None)
                        if primary_k is None:
                            continue
                        bk = breaker_key_for_api_key(prov.name, primary_k.label)
                        if circuit_breakers.can_select(bk, probe_timeout_sec=prov.timeout_sec):
                            return True
                    else:
                        for k in ready_keys:
                            bk = breaker_key_for_api_key(prov.name, k.label)
                            if circuit_breakers.can_select(bk, probe_timeout_sec=prov.timeout_sec):
                                return True
                return False

            if not await _is_model_available(target):
                alt = simple_model if target == complex_model else complex_model
                if alt != target and _is_permitted(alt) and await _is_model_available(alt):
                    target = alt
                    tier = "simple" if target == simple_model else "complex"
                    reason_desc = f"{reason_desc}（首选模型不可用，自动回退至 {alt}）"

        if ctx.key_record is not None:
            grants = list(getattr(ctx.key_record, "model_grants", None) or [])
            enabled_grant_map = {g.model_name: g for g in grants if g.enabled}
            ctx.model_grant = enabled_grant_map.get(target)

        ctx.logical_model = target
        ctx.add_tag(f"smart_route:{tier}")

        # If rate_limit already ran before smart_router (custom priority), enforce target model's RPM/TPM limit
        if ctx.rate_limit_tpm_bucket:
            from app.plugins import rate_limit_plugin

            await rate_limit_plugin.enforce_rerouted_model_limit(ctx)

        return f"智能分流：{trigger_model} → {target}（{reason_desc}）"
