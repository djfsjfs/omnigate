from __future__ import annotations

import json
import time
from typing import Any

from sqlalchemy import update

from app.core.alerts import alert_dispatcher
from app.core.metrics import metrics_collector
from app.core.plugin_engine import BasePlugin, PluginContext
from app.core.pricing import calculate_model_cost
from app.core.security import mask_app_key
from app.db.models import AuditLog, ProviderModel, VirtualKey


class BillingAuditPlugin(BasePlugin):
    name = "billing_audit"
    title = "多维计费、免费额度抵扣与审计落库"
    file_path = "app/plugins/billing_audit.py"
    description = "结合输入/输出/缓存命中价、高低峰分时折扣与免费额度池精确核算费用，扣减预算并写入审计日志。"
    default_priority = 90
    phase = "post"
    default_fail_mode = "open"
    default_enabled = True
    hooks = ["on_stream_chunk", "after_response"]
    default_error_code = "billing_audit_error"
    default_error_message = "计费与审计落库异常（默认自动放行）"
    default_config = {
        "record_ttft": True,
        "currency": "CNY",
    }
    config_schema = [
        {
            "key": "record_ttft",
            "label": "记录首字延迟 (TTFT)",
            "type": "boolean",
            "description": "统计并记录每次模型调用的首字节响应耗时（毫秒）。",
        },
        {
            "key": "currency",
            "label": "计费结算币种",
            "type": "select",
            "options": [
                {"value": "CNY", "label": "人民币 (CNY ¥)"},
                {"value": "USD", "label": "美元 (USD $)"},
            ],
            "description": "计费核算与审计日志展示所使用的默认货币单位。",
        },
    ]

    async def after_response(self, ctx: PluginContext, config: dict[str, Any]) -> str | None:
        ctx.total_ms = max(1, int((time.monotonic() - ctx.started_at) * 1000))
        cand = ctx.selected_candidate
        cost_summary = "¥0.000000"
        free_consumed = 0

        if ctx.cache_hit or ctx.status_code != 200 or cand is None:
            ctx.cost_cny = 0.0
        else:
            breakdown = calculate_model_cost(
                pm=cand.provider_model,
                prompt_tokens=ctx.prompt_tokens,
                completion_tokens=ctx.completion_tokens,
                cached_tokens=ctx.cached_tokens,
                cache_write_tokens=ctx.cache_write_tokens,
            )
            ctx.cost_cny = breakdown.cost_cny
            free_consumed = breakdown.free_tokens_consumed
            cost_summary = breakdown.summary

        if ctx.db is None:
            return f"已计量：{cost_summary}"

        # Deduct model free quota tokens if used
        if cand is not None and free_consumed > 0:
            await ctx.db.execute(
                update(ProviderModel)
                .where(ProviderModel.id == cand.provider_model.id)
                .values(used_free_tokens=ProviderModel.used_free_tokens + free_consumed)
            )

        # Deduct virtual key budget
        if ctx.key_record is not None and ctx.cost_cny > 0:
            await ctx.db.execute(
                update(VirtualKey)
                .where(VirtualKey.id == ctx.key_record.id)
                .values(used_cny=VirtualKey.used_cny + ctx.cost_cny)
            )

        def _extract_preview(content: Any) -> str:
            if isinstance(content, list):
                return " ".join(
                    str(part.get("text", "[媒体]")) if part.get("type") == "text" else f"[{part.get('type', 'media')}]"
                    for part in content
                    if isinstance(part, dict)
                )
            return str(content or "")

        first_user_msg = next(
            (_extract_preview(m.get("content")) for m in ctx.original_messages if m.get("role") == "user"),
            "",
        )[:220]

        provider_label = (
            "response_cache 命中"
            if ctx.cache_hit
            else (cand.provider.name if cand else "gateway_blocked")
        )
        key_label = "" if ctx.cache_hit or not cand else cand.key_label

        trace_snapshot = [t.to_dict() for t in ctx.plugin_trace]
        trace_snapshot.append(
            {
                "plugin": self.name,
                "priority": 90,
                "phase": "post",
                "status": "ok",
                "detail": f"计费落库：{ctx.prompt_tokens + ctx.completion_tokens} tok · {cost_summary}",
                "duration_ms": 1.0,
            }
        )

        log = AuditLog(
            request_id=ctx.request_id,
            key_value=mask_app_key(ctx.api_key),
            logical_model=ctx.logical_model,
            provider_name=provider_label,
            provider_key_label=key_label,
            status_code=ctx.status_code,
            tags=",".join(ctx.tags),
            ttft_ms=ctx.ttft_ms,
            total_ms=ctx.total_ms,
            prompt_tokens=ctx.prompt_tokens,
            completion_tokens=ctx.completion_tokens,
            cost_cny=ctx.cost_cny,
            department=(getattr(ctx.key_record, "department", "") if ctx.key_record else "") or "默认部门",
            caller_user=(ctx.caller_user or "")[:120],
            caller_trace_id=(ctx.caller_trace_id or "")[:120],
            prompt_preview=first_user_msg,
            plugin_trace_json=json.dumps(trace_snapshot, ensure_ascii=False),
        )
        ctx.db.add(log)
        await ctx.db.commit()

        # Feed Prometheus metrics
        metrics_collector.record_request(
            model=ctx.logical_model,
            provider=provider_label,
            status_code=ctx.status_code,
            ttft_ms=ctx.ttft_ms,
            prompt_tokens=ctx.prompt_tokens,
            completion_tokens=ctx.completion_tokens,
            cost_cny=ctx.cost_cny,
            cache_hit=ctx.cache_hit,
            fallback_triggered=ctx.fallback_triggered,
            blocked="blocked" in ctx.tags,
            department=(getattr(ctx.key_record, "department", "") if ctx.key_record else "") or "默认部门",
        )

        # Fire non-blocking Webhook alerts for budget thresholds & security blocks
        if ctx.key_record is not None and ctx.key_record.budget_cny > 0 and ctx.cost_cny > 0:
            new_used = ctx.key_record.used_cny + ctx.cost_cny
            ratio = new_used / ctx.key_record.budget_cny
            if ratio >= 1.0:
                alert_dispatcher.fire_and_forget(
                    event="budget_exhausted",
                    dedupe_key=f"app:{ctx.key_record.id}",
                    severity="critical",
                    title=f"应用「{ctx.key_record.name}」预算已耗尽",
                    detail=f"累计消耗 ¥{new_used:.4f} / 上限 ¥{ctx.key_record.budget_cny:.2f}",
                )
            elif ratio >= 0.8:
                alert_dispatcher.fire_and_forget(
                    event="budget_warn",
                    dedupe_key=f"app:{ctx.key_record.id}",
                    severity="warning",
                    title=f"应用「{ctx.key_record.name}」预算使用超 80%",
                    detail=f"当前已用 ¥{new_used:.4f} / 上限 ¥{ctx.key_record.budget_cny:.2f}（{ratio * 100:.1f}%）",
                )
        if "blocked" in ctx.tags and ctx.status_code in {400, 403, 429}:
            alert_dispatcher.fire_and_forget(
                event="security_block",
                dedupe_key=f"block:{ctx.blocked_code or ctx.status_code}",
                severity="warning",
                title=f"网关策略拦截（HTTP {ctx.status_code}）",
                detail=f"模型 {ctx.logical_model} · 错误码 {ctx.blocked_code} · {ctx.blocked_message}",
            )

        # Fire async shadow traffic mirror if sampled by router_fallback
        shadow_target = ctx.extra_params.pop("_shadow_target_model", None)
        if shadow_target and ctx.status_code == 200 and not ctx.extra_params.get("_is_shadow"):
            import asyncio
            import copy
            from app.core.plugin_engine import PluginContext as _PC, plugin_manager as _pm
            from app.core.upstream import execute_non_stream_with_fallback as _exec_ns
            from app.db.database import AsyncSessionLocal as _ASL

            async def _run_shadow() -> None:
                try:
                    async with _ASL() as sdb:
                        s_ctx = _PC(
                            api_key=ctx.api_key,
                            logical_model=str(shadow_target),
                            messages=copy.deepcopy(ctx.original_messages),
                            stream=False,
                            temperature=ctx.temperature,
                            max_tokens=ctx.max_tokens,
                            extra_params={"_is_shadow": True},
                            db=sdb,
                        )
                        s_ctx.add_tag("shadow")
                        await _pm.run_before_request(s_ctx)
                        await _exec_ns(s_ctx)
                        await _pm.run_after_response(s_ctx)
                except Exception:
                    pass

            try:
                asyncio.get_running_loop().create_task(_run_shadow())
            except RuntimeError:
                pass

        return f"计费落库：{ctx.prompt_tokens}+{ctx.completion_tokens} tok · {cost_summary} · {ctx.total_ms}ms"
