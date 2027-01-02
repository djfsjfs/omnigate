from __future__ import annotations

import json
import time
from typing import Any

from sqlalchemy import case, select, update

from app.config import settings
from app.core.adaptive_router import adaptive_router
from app.core.alerts import alert_dispatcher
from app.core.finops_reports import deduct_department_budget
from app.core.log_storage import log_storage
from app.core.metrics import metrics_collector
from app.core.otel_exporter import otel_exporter
from app.core.plugin_engine import BasePlugin, PluginContext
from app.core.pricing import calculate_model_cost
from app.core.quality_judge import quality_judge
from app.core.replay_capture import replay_capture
from app.core.security import mask_app_key
from app.db.models import AuditLog, ProviderModel, ShadowCompareRecord, VirtualKey
from app.plugins.end_user_quota import deduct_end_user_quota

import weakref

_SHADOW_SEMAPHORES: "weakref.WeakKeyDictionary[Any, Any]" = weakref.WeakKeyDictionary()
_SHADOW_TASKS: set[Any] = set()
_MAX_SHADOW_TASKS = 32


def _get_shadow_semaphore():
    import asyncio

    loop = asyncio.get_running_loop()
    sem = _SHADOW_SEMAPHORES.get(loop)
    if sem is None:
        sem = asyncio.Semaphore(5)
        _SHADOW_SEMAPHORES[loop] = sem
    return sem


class BillingAuditPlugin(BasePlugin):
    name = "billing_audit"
    title = "多维计费、免费额度抵扣与审计落库"
    file_path = "app/plugins/billing_audit.py"
    description = "结合输入/输出/缓存命中价、高低峰分时折扣与免费额度池精确核算费用，扣减预算并写入审计日志。"
    default_priority = 90
    phase = "post"
    stage = "billing_telemetry"
    kernel_invariant = True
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
        billing_breakdown_payload: dict[str, Any] | None = None

        # Snapshot VirtualKey fields BEFORE any DB query/bulk SQL update so we never
        # touch expired ORM attributes on an AsyncSession (avoids MissingGreenlet).
        key_id = ctx.key_record.id if ctx.key_record is not None else None
        key_name = ctx.key_record.name if ctx.key_record is not None else ""
        key_budget_cny = float(ctx.key_record.budget_cny or 0.0) if ctx.key_record is not None else 0.0
        key_prev_used_cny = float(ctx.key_record.used_cny or 0.0) if ctx.key_record is not None else 0.0
        key_masked = (
            (getattr(ctx.key_record, "key_masked", "") or "")
            if ctx.key_record is not None
            else ""
        ) or mask_app_key(ctx.api_key)
        key_department = (getattr(ctx.key_record, "department", "") if ctx.key_record is not None else "") or "默认部门"

        has_billable_tokens = (ctx.prompt_tokens + ctx.completion_tokens) > 0
        has_billable_metrics = bool(ctx.billing_metrics) or (
            cand is not None and (getattr(cand.provider_model, "billing_mode", "token") or "token") != "token"
        )
        if ctx.cache_hit or cand is None or (ctx.status_code != 200 and not has_billable_tokens):
            ctx.cost_cny = 0.0
            if ctx.cache_hit:
                billing_breakdown_payload = {
                    "source": "recorded",
                    "billing_mode": "cache_hit",
                    "plugin_name": "response_cache",
                    "matched_tier": "",
                    "formula_used": "",
                    "extracted_metrics": {},
                    "extracted_sources": {},
                    "base_cost_cny": 0.0,
                    "applied_discount": 0.0,
                    "in_off_peak": False,
                    "free_tokens_consumed": 0,
                    "cost_cny": 0.0,
                    "summary": "语义/精确缓存命中（¥0）",
                }
        else:
            # Z11: Refresh free quota balance from DB (no_autoflush) to avoid stale snapshot over-granting
            if ctx.db is not None and int(getattr(cand.provider_model, "free_quota_tokens", 0) or 0) > 0:
                with ctx.db.no_autoflush:
                    fresh_used = await ctx.db.scalar(
                        select(ProviderModel.used_free_tokens).where(ProviderModel.id == cand.provider_model.id)
                    )
                if fresh_used is not None:
                    cand.provider_model.used_free_tokens = int(fresh_used)
            breakdown = calculate_model_cost(
                pm=cand.provider_model,
                prompt_tokens=ctx.prompt_tokens,
                completion_tokens=ctx.completion_tokens,
                cached_tokens=ctx.cached_tokens,
                cache_write_tokens=ctx.cache_write_tokens,
                billing_metrics=ctx.billing_metrics,
                request_data=ctx.raw_request_body,
                response_data=ctx.raw_response_body,
            )
            ctx.cost_cny = breakdown.cost_cny
            free_consumed = breakdown.free_tokens_consumed
            cost_summary = breakdown.summary
            if breakdown.billing_mode and breakdown.billing_mode != "token":
                ctx.add_tag(f"billing:{breakdown.billing_mode}")
            used_custom_rule = bool(
                breakdown.plugin_name
                or breakdown.formula_used
                or (breakdown.billing_mode and breakdown.billing_mode != "token")
            )
            if not has_billable_tokens and not has_billable_metrics and not used_custom_rule:
                ctx.cost_cny = 0.0
            compact_metrics: dict[str, Any] = {}
            for mk, mv in (breakdown.extracted_metrics or {}).items():
                if isinstance(mv, (int, float, bool)):
                    compact_metrics[str(mk)[:64]] = mv
                elif isinstance(mv, str):
                    compact_metrics[str(mk)[:64]] = mv[:120]
            billing_breakdown_payload = {
                "source": "recorded",
                "billing_mode": breakdown.billing_mode or "token",
                "plugin_name": breakdown.plugin_name or "",
                "matched_tier": breakdown.matched_tier or "",
                "formula_used": (breakdown.formula_used or "")[:240],
                "extracted_metrics": compact_metrics,
                "extracted_sources": {
                    str(k)[:64]: str(v)[:120]
                    for k, v in (breakdown.extracted_sources or {}).items()
                },
                "base_cost_cny": round(float(breakdown.base_cost_cny or 0.0), 6),
                "applied_discount": breakdown.applied_discount,
                "in_off_peak": bool(breakdown.in_off_peak),
                "free_tokens_consumed": free_consumed,
                "billable_prompt_tokens": breakdown.billable_prompt_tokens,
                "billable_cached_tokens": breakdown.billable_cached_tokens,
                "billable_completion_tokens": breakdown.billable_completion_tokens,
                "cost_cny": round(float(ctx.cost_cny or 0.0), 6),
                "summary": cost_summary[:240],
            }

        if ctx.db is None:
            return f"已计量：{cost_summary}"

        # Deduct model free quota tokens if used (clamped to free_quota_tokens to prevent concurrent overspend)
        if cand is not None and free_consumed > 0:
            from sqlalchemy import case

            await ctx.db.execute(
                update(ProviderModel)
                .where(ProviderModel.id == cand.provider_model.id)
                .values(
                    used_free_tokens=case(
                        (
                            ProviderModel.used_free_tokens + free_consumed > ProviderModel.free_quota_tokens,
                            ProviderModel.free_quota_tokens,
                        ),
                        else_=ProviderModel.used_free_tokens + free_consumed,
                    )
                )
                .execution_options(synchronize_session=False)
            )

        is_shadow = bool(ctx.extra_params.get("_is_shadow"))

        # Deduct virtual key budget, shared department budget pool (#5) & end-user quota (#6)
        # Shadow requests are never billed against primary app/dept/user quotas.
        if key_id is not None and ctx.cost_cny > 0 and not is_shadow:
            await ctx.db.execute(
                update(VirtualKey)
                .where(VirtualKey.id == key_id)
                .values(used_cny=VirtualKey.used_cny + ctx.cost_cny)
                .execution_options(synchronize_session=False)
            )
            await deduct_department_budget(ctx.db, key_department, ctx.cost_cny)
            await deduct_end_user_quota(ctx.db, ctx.caller_user, ctx.cost_cny)

        def _extract_preview(content: Any) -> str:
            if isinstance(content, list):
                return " ".join(
                    str(part.get("text", "[媒体]"))
                    if part.get("type") in {"text", "input_text"}
                    else f"[{part.get('type', 'media')}]"
                    for part in content
                    if isinstance(part, dict)
                )
            return str(content or "")

        preview_src_msgs = ctx.messages if ctx.pii_hit else (ctx.original_messages or ctx.messages)
        raw_first_user_msg = next(
            (_extract_preview(m.get("content")) for m in preview_src_msgs if m.get("role") == "user"),
            "",
        )
        first_user_msg = replay_capture.sanitize_text(raw_first_user_msg)[:220]
        sanitized_resp_preview = replay_capture.sanitize_text(ctx.raw_response_text or ctx.response_text or "")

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

        replay_json = replay_capture.build_snapshot_json(ctx) if not is_shadow else ""
        full_resp_payload: dict[str, Any] | None = None
        if log_storage.capture_full_response and not is_shadow:
            sanitized_reasoning = replay_capture.sanitize_text(
                ctx.raw_response_reasoning or ctx.response_reasoning or ""
            )
            if sanitized_resp_preview or sanitized_reasoning:
                full_resp_payload = {
                    "response_text": sanitized_resp_preview,
                    "reasoning_text": sanitized_reasoning,
                    "finish_reason": ctx.finish_reason,
                }

        artifacts = await log_storage.write_audit_artifacts(
            request_id=ctx.request_id,
            plugin_trace=trace_snapshot,
            replay_payload_json=replay_json,
            full_response_payload=full_resp_payload,
            billing_breakdown=billing_breakdown_payload if not is_shadow else None,
            meta={
                "logical_model": (ctx.logical_model or "")[:120],
                "provider_name": (provider_label or "")[:100],
                "status_code": ctx.status_code,
                "tags": list(ctx.tags),
                "department": key_department,
                "caller_user": (ctx.caller_user or "")[:120],
                "prompt_preview": first_user_msg,
                "blocked_code": ctx.blocked_code,
                "blocked_message": ctx.blocked_message,
            },
        )

        log = AuditLog(
            request_id=ctx.request_id,
            key_value=key_masked,
            logical_model=(ctx.logical_model or "")[:120],
            provider_name=(provider_label or "")[:100],
            provider_key_label=(key_label or "")[:80],
            status_code=ctx.status_code,
            tags=",".join(ctx.tags)[:255],
            ttft_ms=ctx.ttft_ms,
            total_ms=ctx.total_ms,
            prompt_tokens=ctx.prompt_tokens,
            completion_tokens=ctx.completion_tokens,
            cached_tokens=ctx.cached_tokens,
            cache_write_tokens=ctx.cache_write_tokens,
            free_tokens_consumed=free_consumed,
            cost_cny=ctx.cost_cny,
            department=key_department,
            caller_user=(ctx.caller_user or "")[:120],
            caller_trace_id=(ctx.caller_trace_id or "")[:120],
            cost_tags=(ctx.cost_tags or "")[:255],
            prompt_preview=first_user_msg,
            request_payload_json=artifacts.inline_payload_json,
            plugin_trace_json=artifacts.inline_trace_json,
            payload_uri=artifacts.payload_uri,
            trace_ref=artifacts.trace_ref,
        )
        ctx.db.add(log)
        await ctx.db.commit()

        # Feed adaptive EWMA latency & health router (#1) on success only; failures are recorded
        # per-candidate in upstream.py / protocols.py (avoids double-counting and avoids blaming
        # healthy upstreams for client 400/422/499 disconnects).
        if cand is not None and not ctx.cache_hit and ctx.status_code == 200:
            adaptive_router.record_outcome(
                cand.provider_model.id,
                float(ctx.ttft_ms or ctx.total_ms or 1),
                True,
                label=f"{cand.provider.name} / {cand.provider_model.model_name}",
            )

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
            department=key_department,
        )

        # Export OpenTelemetry OTLP/HTTP trace span asynchronously (#8)
        otel_exporter.export_async(ctx, provider_label)

        # Optional online traffic quality sampling (#9) — skip shadow, embeddings & pure tool_calls responses
        if (
            not ctx.extra_params.get("_is_shadow")
            and not ctx.extra_params.get("_skip_quality_eval")
            and "embeddings" not in ctx.tags
            and (ctx.response_text or not ctx.response_tool_calls)
        ):
            quality_judge.maybe_schedule(
                request_id=ctx.request_id,
                logical_model=ctx.logical_model,
                provider_name=provider_label,
                prompt=first_user_msg,
                response=sanitized_resp_preview,
                status_code=ctx.status_code,
            )

        # Fire non-blocking Webhook alerts for budget thresholds & security blocks (never for shadow traffic)
        if not is_shadow and key_id is not None and key_budget_cny > 0 and ctx.cost_cny > 0:
            new_used = key_prev_used_cny + ctx.cost_cny
            ratio = new_used / key_budget_cny
            if ratio >= 1.0:
                alert_dispatcher.fire_and_forget(
                    event="budget_exhausted",
                    dedupe_key=f"app:{key_id}",
                    severity="critical",
                    title=f"应用「{key_name}」预算已耗尽",
                    detail=f"累计消耗 ¥{new_used:.4f} / 上限 ¥{key_budget_cny:.2f}",
                )
            elif ratio >= 0.8:
                alert_dispatcher.fire_and_forget(
                    event="budget_warn",
                    dedupe_key=f"app:{key_id}",
                    severity="warning",
                    title=f"应用「{key_name}」预算使用超 80%",
                    detail=f"当前已用 ¥{new_used:.4f} / 上限 ¥{key_budget_cny:.2f}（{ratio * 100:.1f}%）",
                )
        if "blocked" in ctx.tags and ctx.status_code in {400, 403, 429}:
            alert_dispatcher.fire_and_forget(
                event="security_block",
                dedupe_key=f"block:{ctx.blocked_code or ctx.status_code}",
                severity="warning",
                title=f"网关策略拦截（HTTP {ctx.status_code}）",
                detail=f"模型 {ctx.logical_model} · 错误码 {ctx.blocked_code} · {ctx.blocked_message}",
            )

        # Fire async shadow traffic mirror if sampled by router_fallback (#2)
        shadow_target = ctx.extra_params.pop("_shadow_target_model", None)
        if shadow_target and ctx.status_code == 200 and not is_shadow and len(_SHADOW_TASKS) < _MAX_SHADOW_TASKS:
            import asyncio
            import copy
            from app.core.plugin_engine import PluginContext as _PC, plugin_manager as _pm
            from app.core.upstream import execute_non_stream_with_fallback as _exec_ns
            from app.db.database import AsyncSessionLocal as _ASL

            primary_req_id = ctx.request_id
            primary_model = ctx.logical_model
            primary_ms = ctx.total_ms
            primary_cost = float(ctx.cost_cny or 0.0)
            primary_toks = int(ctx.prompt_tokens or 0) + int(ctx.completion_tokens or 0)
            primary_resp = sanitized_resp_preview
            primary_prompt = first_user_msg
            shadow_msgs = copy.deepcopy(ctx.original_messages)
            shadow_allowed_regions = str(ctx.extra_params.get("_allowed_regions") or "").strip()
            shadow_extra_base = {
                k: copy.deepcopy(v)
                for k, v in (ctx.extra_params or {}).items()
                if not str(k).startswith("_") and k != "stream_options"
            }

            async def _run_shadow() -> None:
                from app.plugins import auth_quota_plugin as _aqp

                sem = _get_shadow_semaphore()
                async with sem:
                    s_ctx = None
                    try:
                        async with _ASL() as sdb:
                            shadow_extra: dict[str, Any] = copy.deepcopy(shadow_extra_base)
                            shadow_extra["_is_shadow"] = True
                            if shadow_allowed_regions:
                                shadow_extra["_allowed_regions"] = shadow_allowed_regions
                            s_ctx = _PC(
                                api_key=ctx.api_key,
                                logical_model=str(shadow_target),
                                messages=shadow_msgs,
                                stream=False,
                                temperature=ctx.temperature,
                                max_tokens=ctx.max_tokens,
                                extra_params=shadow_extra,
                                internal_trusted=True,
                                db=sdb,
                            )
                            s_ctx.add_tag("shadow")
                            await _pm.run_before_request(s_ctx)
                            await _exec_ns(s_ctx)
                            await _pm.run_after_response(s_ctx)

                            shadow_resp_safe = replay_capture.sanitize_text(
                                s_ctx.raw_response_text or s_ctx.response_text or ""
                            )
                            p_score, _, _ = quality_judge._heuristic_score(primary_prompt, primary_resp)
                            s_score, _, _ = quality_judge._heuristic_score(primary_prompt, shadow_resp_safe)
                            s_detail = await log_storage.write_detail_doc(
                                "shadow_compare_details",
                                primary_req_id,
                                {
                                    "primary_request_id": primary_req_id,
                                    "primary_model": primary_model,
                                    "shadow_model": str(shadow_target),
                                    "prompt_preview": primary_prompt[:220],
                                    "primary_preview": primary_resp[:220],
                                    "shadow_preview": shadow_resp_safe[:220],
                                },
                            )
                            sdb.add(
                                ShadowCompareRecord(
                                    primary_request_id=primary_req_id,
                                    primary_model=primary_model,
                                    shadow_model=str(shadow_target),
                                    primary_ms=primary_ms,
                                    shadow_ms=int(s_ctx.total_ms or 0),
                                    primary_cost_cny=primary_cost,
                                    shadow_cost_cny=float(s_ctx.cost_cny or 0.0),
                                    primary_tokens=primary_toks,
                                    shadow_tokens=int(s_ctx.prompt_tokens or 0) + int(s_ctx.completion_tokens or 0),
                                    primary_score=p_score,
                                    shadow_score=s_score,
                                    shadow_status=int(s_ctx.status_code or 200),
                                    prompt_preview="" if s_detail.stored_externally else primary_prompt[:220],
                                    primary_preview="" if s_detail.stored_externally else primary_resp[:220],
                                    shadow_preview="" if s_detail.stored_externally else shadow_resp_safe[:220],
                                    detail_ref=s_detail.detail_ref,
                                )
                            )
                            await sdb.commit()
                    except Exception as exc:
                        err_status = int(getattr(exc, "status_code", 0) or 502)
                        if s_ctx is not None:
                            s_ctx.status_code = err_status
                            try:
                                await _pm.run_on_error(s_ctx, exc)
                            except Exception:
                                pass
                            if not s_ctx._after_response_dispatched:
                                try:
                                    await _pm.run_after_response(s_ctx)
                                except Exception:
                                    pass
                        try:
                            async with _ASL() as err_db:
                                p_score, _, _ = quality_judge._heuristic_score(primary_prompt, primary_resp)
                                err_preview = replay_capture.sanitize_text(f"[影子执行失败] {exc}")[:220]
                                err_db.add(
                                    ShadowCompareRecord(
                                        primary_request_id=primary_req_id,
                                        primary_model=primary_model,
                                        shadow_model=str(shadow_target),
                                        primary_ms=primary_ms,
                                        shadow_ms=int(getattr(s_ctx, "total_ms", 0) or 0),
                                        primary_cost_cny=primary_cost,
                                        shadow_cost_cny=float(getattr(s_ctx, "cost_cny", 0.0) or 0.0),
                                        primary_tokens=primary_toks,
                                        shadow_tokens=int(getattr(s_ctx, "prompt_tokens", 0) or 0)
                                        + int(getattr(s_ctx, "completion_tokens", 0) or 0),
                                        primary_score=p_score,
                                        shadow_score=0.0,
                                        shadow_status=err_status,
                                        prompt_preview=primary_prompt[:220],
                                        primary_preview=primary_resp[:220],
                                        shadow_preview=err_preview,
                                    )
                                )
                                await err_db.commit()
                        except Exception:
                            pass
                    finally:
                        if s_ctx is not None:
                            _aqp.release_for_ctx(s_ctx)

            try:
                task = asyncio.get_running_loop().create_task(_run_shadow())
                _SHADOW_TASKS.add(task)
                task.add_done_callback(_SHADOW_TASKS.discard)
            except RuntimeError:
                pass

        return f"计费落库：{ctx.prompt_tokens}+{ctx.completion_tokens} tok · {cost_summary} · {ctx.total_ms}ms"
