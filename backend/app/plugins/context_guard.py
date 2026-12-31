from __future__ import annotations

from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import selectinload

from app.core.plugin_engine import BasePlugin, PluginBlockError, PluginContext
from app.core.providers import provider_registry
from app.core.upstream import estimate_tokens
from app.db.models import Provider, ProviderModel


class ContextGuardPlugin(BasePlugin):
    name = "context_guard"
    title = "上下文窗口保护与历史裁剪"
    file_path = "app/plugins/context_guard.py"
    description = "发往上游前预估多轮对话 Token 规模：超限时可自动改道至更大上下文模型、智能裁剪早期历史（严格保持 tool_call/tool 成对完整），或直接 400 拦截。"
    default_priority = 22
    phase = "pre"
    default_fail_mode = "closed"
    default_enabled = False
    hooks = ["before_request"]
    default_error_code = "context_window_exceeded"
    default_error_message = "输入上下文长度超出允许窗口，请精简历史消息后重试"
    default_config = {
        "max_input_tokens": 0,
        "action": "truncate",
        "keep_min_recent_messages": 2,
    }
    config_schema = [
        {
            "key": "max_input_tokens",
            "label": "最大输入 Token 上限（0 表示自动读取模型规格）",
            "type": "integer",
            "unit": "tokens",
            "min": 0,
            "max": 2000000,
            "step": 1024,
            "description": "设为 0 时自动使用目标模型配置的 max_input_tokens / context_length；大于 0 时按此硬上限执行保护。",
        },
        {
            "key": "action",
            "label": "超限处理策略",
            "type": "select",
            "options": [
                {"value": "truncate", "label": "智能裁剪早期历史（保留 System + 最近轮次与 Tool 成对关系）"},
                {"value": "auto_route_larger", "label": "优先自动改道至更大上下文模型（无更大模型时再裁剪）"},
                {"value": "reject", "label": "直接 400 拦截拒绝"},
            ],
            "description": "智能裁剪与自动改道均可保障多轮 AI Agent 不中断，拒绝模式适用于严格合规或成本封顶场景。",
        },
        {
            "key": "keep_min_recent_messages",
            "label": "裁剪时最少保留最近消息数",
            "type": "integer",
            "unit": "条",
            "min": 1,
            "max": 20,
            "step": 1,
            "description": "裁剪早期对话时，至少保留末尾 N 条非 System 消息以确保当前提问完整。",
        },
    ]

    async def _resolve_token_limit(self, ctx: PluginContext, config: dict[str, Any]) -> int:
        configured = int(config.get("max_input_tokens", 0) or 0)
        if configured > 0:
            return configured
        if ctx.db is not None:
            row = (
                await ctx.db.execute(
                    select(ProviderModel)
                    .join(Provider, ProviderModel.provider_id == Provider.id)
                    .where(
                        ProviderModel.model_name == ctx.logical_model,
                        ProviderModel.enabled.is_(True),
                        Provider.enabled.is_(True),
                    )
                    .order_by(ProviderModel.priority, ProviderModel.id)
                    .limit(1)
                )
            ).scalar_one_or_none()
            if row is not None:
                return int(row.max_input_tokens or row.context_length or 128000)
        return 128000

    @staticmethod
    def _is_model_allowed_for_app(ctx: PluginContext, model_name: str) -> bool:
        vk = ctx.key_record
        if vk is None:
            return True
        mode = (getattr(vk, "model_access_mode", None) or "all").strip().lower()
        grants = list(getattr(vk, "model_grants", None) or [])
        if mode == "restricted":
            return any(g.enabled and g.model_name == model_name for g in grants)
        legacy = [m.strip() for m in (getattr(vk, "allowed_models", None) or "*").split(",") if m.strip()]
        if legacy and "*" not in legacy:
            return (model_name in legacy) or any(g.enabled and g.model_name == model_name for g in grants)
        return True

    async def _find_larger_model(self, ctx: PluginContext, needed_tokens: int) -> str | None:
        if ctx.db is None:
            return None
        import json as _json
        from app.core.circuit_breaker import circuit_breakers
        from app.core.providers import breaker_key_for_api_key
        from app.plugins.router_fallback import RouterFallbackPlugin

        allowed_regions, conflict = RouterFallbackPlugin._resolve_allowed_regions(ctx)
        if conflict:
            return None
        # Check if current model has any real (non-mock) provider so we never silently reroute production traffic into Mock
        cur_has_real = (
            await ctx.db.execute(
                select(ProviderModel.id)
                .join(Provider, ProviderModel.provider_id == Provider.id)
                .where(
                    ProviderModel.enabled.is_(True),
                    Provider.enabled.is_(True),
                    ProviderModel.model_name == ctx.logical_model,
                    Provider.adapter_type != "mock",
                )
                .limit(1)
            )
        ).scalar_one_or_none() is not None

        rows = (
            await ctx.db.execute(
                select(ProviderModel)
                .join(Provider, ProviderModel.provider_id == Provider.id)
                .options(selectinload(ProviderModel.provider).selectinload(Provider.api_keys))
                .where(
                    ProviderModel.enabled.is_(True),
                    Provider.enabled.is_(True),
                    ProviderModel.model_name != ctx.logical_model,
                )
                .order_by(ProviderModel.max_input_tokens.asc(), ProviderModel.context_length.asc())
            )
        ).scalars().all()
        for pm in rows:
            if not self._is_model_allowed_for_app(ctx, pm.model_name):
                continue
            prov = pm.provider
            if cur_has_real and prov.adapter_type == "mock":
                continue
            if allowed_regions is not None:
                prov_reg = (getattr(prov, "region_tag", "") or "").strip().lower()
                if not prov_reg or prov_reg not in allowed_regions:
                    continue
            # Ensure target model supports text chat output (skip pure embedding models)
            try:
                out_mods = _json.loads(getattr(pm, "output_modalities_json", '["text"]') or '["text"]')
            except Exception:
                out_mods = ["text"]
            if isinstance(out_mods, list) and out_mods and "text" not in out_mods:
                continue
            if pm.stop_on_free_exhausted and pm.free_quota_tokens > 0 and pm.used_free_tokens >= pm.free_quota_tokens:
                continue
            cap = int(pm.max_input_tokens or pm.context_length or 0)
            if cap < needed_tokens:
                continue
            adapter = provider_registry.get(prov.adapter_type)
            if not adapter.preset.requires_api_key and not prov.api_keys:
                if not circuit_breakers.can_select(
                    breaker_key_for_api_key(prov.name, "免Key"), probe_timeout_sec=prov.timeout_sec
                ):
                    continue
            else:
                ready_keys = [
                    k
                    for k in prov.api_keys
                    if k.enabled
                    and adapter.is_key_ready(prov, k)
                    and circuit_breakers.can_select(
                        breaker_key_for_api_key(prov.name, k.label), probe_timeout_sec=prov.timeout_sec
                    )
                ]
                if not ready_keys:
                    continue
                if pm.bound_key_id is not None and not pm.fallback_to_backup_keys:
                    if not any(k.id == pm.bound_key_id for k in ready_keys):
                        continue
            return pm.model_name
        return None

    @staticmethod
    def _estimate_message_tokens(msg: dict[str, Any]) -> int:
        tok = estimate_tokens(msg.get("content")) + 4
        tcs = msg.get("tool_calls")
        if isinstance(tcs, list) and tcs:
            import json as _json

            tok += estimate_tokens(_json.dumps(tcs, ensure_ascii=False, default=str))
        return tok

    async def before_request(self, ctx: PluginContext, config: dict[str, Any]) -> str | None:
        if not ctx.messages or ctx.extra_params.get("_skip_context_guard"):
            return None
        limit = await self._resolve_token_limit(ctx, config)
        msg_tokens = [self._estimate_message_tokens(m) for m in ctx.messages]
        total_est = sum(msg_tokens)
        if total_est <= limit:
            return f"上下文校验通过（预估 {total_est} / 上限 {limit} tok）"

        action = str(config.get("action") or "truncate").strip().lower()
        if action == "reject":
            raise PluginBlockError(
                400,
                "context_window_exceeded",
                f"输入上下文预估 {total_est} tokens，超过上限 {limit} tokens",
                self.name,
            )

        if action == "auto_route_larger" and "budget_downgrade" not in ctx.tags:
            larger = await self._find_larger_model(ctx, total_est)
            if larger:
                old_model = ctx.logical_model
                ctx.logical_model = larger
                if ctx.key_record is not None:
                    grants = list(getattr(ctx.key_record, "model_grants", None) or [])
                    ctx.model_grant = next((g for g in grants if g.enabled and g.model_name == larger), None)
                from app.plugins import rate_limit_plugin

                await rate_limit_plugin.enforce_rerouted_model_limit(ctx)
                ctx.add_tag("context_reroute")
                return f"上下文超限（{total_est} > {limit} tok），自动改道至大窗口模型：{old_model} → {larger}"

        # Smart truncate: preserve system messages + keep as many recent turns as fit in budget
        keep_min = max(1, int(config.get("keep_min_recent_messages", 2) or 1))
        sys_msgs: list[tuple[dict[str, Any], int]] = []
        non_sys: list[tuple[dict[str, Any], int]] = []
        for m, tok in zip(ctx.messages, msg_tokens):
            if m.get("role") in {"system", "developer"}:
                sys_msgs.append((m, tok))
            else:
                non_sys.append((m, tok))

        sys_cost = sum(t for _, t in sys_msgs)
        kept_recent: list[tuple[dict[str, Any], int]] = []
        running = sys_cost

        for item in reversed(non_sys):
            msg, tok = item
            if len(kept_recent) < keep_min or running + tok <= limit:
                kept_recent.append(item)
                running += tok
            else:
                break

        kept_recent.reverse()

        # Tool-call pair integrity: never start kept_recent with an orphaned role=="tool" message
        # (including parallel tool_calls where multiple contiguous tool messages follow one assistant).
        start_idx = len(non_sys) - len(kept_recent)
        while kept_recent and kept_recent[0][0].get("role") == "tool":
            # Scan backwards across contiguous tool messages to locate the matching assistant(tool_calls)
            scan = start_idx - 1
            while scan >= 0 and non_sys[scan][0].get("role") == "tool":
                scan -= 1
            if scan >= 0 and non_sys[scan][0].get("role") == "assistant" and non_sys[scan][0].get("tool_calls"):
                prepend_slice = non_sys[scan:start_idx]
                kept_recent = prepend_slice + kept_recent
                running += sum(t for _, t in prepend_slice)
                start_idx = scan
                break
            # No matching assistant tool_calls before it -> drop only if a non-empty message remains
            if len(kept_recent) == 1 and not sys_msgs:
                break
            removed = kept_recent.pop(0)
            running = max(sys_cost, running - removed[1])
            start_idx += 1

        if not kept_recent and non_sys:
            kept_recent = [non_sys[-1]]
            running = sys_cost + non_sys[-1][1]

        dropped = len(non_sys) - len(kept_recent)
        if dropped > 0:
            ctx.messages = [m for m, _ in sys_msgs] + [m for m, _ in kept_recent]
            saved = max(0, total_est - running)
            ctx.add_tag("trimmed")
            return f"触发上下文裁剪：移除早期 {dropped} 条历史消息，节省约 {saved} tok（保留 {running}/{limit} tok）"

        return f"上下文已尽量保留最近 {len(kept_recent)} 条消息（预估 {running} tok）"
