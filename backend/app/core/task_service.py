from __future__ import annotations

import asyncio
import copy
from datetime import datetime, timedelta, timezone
import json
import logging
import time
from typing import Any
import uuid

from fastapi import HTTPException
import httpx
from sqlalchemy import case, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.adaptive_router import adaptive_router
from app.core.async_protocols import (
    DEFAULT_EXTRACTORS,
    TERMINAL_TASK_STATUSES,
    extract_async_fields,
    merge_preset_execution_config,
    parse_execution_config,
    render_body_template,
    resolve_safe_dynamic_poll_url,
    rewrite_task_id_in_payload,
)
from app.core.circuit_breaker import circuit_breakers
from app.core.finops_reports import deduct_department_budget
from app.core.http_client import get_http_client
from app.core.log_storage import log_storage
from app.core.plugin_engine import PluginBlockError, PluginContext
from app.core.pricing import calculate_model_cost
from app.core.providers import (
    _BLOCKED_TRANSPORT_HEADERS,
    breaker_key_for_api_key,
    provider_registry,
    resolve_lifecycle_url,
    safe_encode_task_id,
)
from app.core.replay_capture import replay_capture
from app.core.security import decrypt_secret, mask_app_key, validate_upstream_base_url_async
from app.core.upstream import UpstreamError
from app.db.database import AsyncSessionLocal
from app.db.models import AuditLog, GatewayTask, Provider, ProviderApiKey, ProviderModel, VirtualKey
from app.plugins import auth_quota_plugin
from app.plugins.end_user_quota import deduct_end_user_quota

logger = logging.getLogger("omnigate.async_tasks")

_GATEWAY_CONTROL_KEYS = frozenset({"wait", "sync_wait_timeout", "async_mode"})
_CLIENT_POLL_THROTTLE_SEC = 1.5
_ACTIVE_CLIENT_RECONCILE_DEFER_SEC = 30
_RECONCILE_BACKOFF_SECS = (15, 30, 60, 120, 300)


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _as_utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _safe_json_loads(raw: str | None, default: Any) -> Any:
    if not raw:
        return copy.deepcopy(default)
    try:
        parsed = json.loads(raw)
        return parsed if parsed is not None else copy.deepcopy(default)
    except (TypeError, ValueError):
        return copy.deepcopy(default)


def _merge_stage_headers(base_headers: dict[str, str], stage_headers: dict[str, Any] | None) -> dict[str, str]:
    headers = dict(base_headers)
    if not isinstance(stage_headers, dict):
        return headers
    for k, v in stage_headers.items():
        clean_k = str(k or "").replace("\r", "").replace("\n", "").strip()
        clean_v = str(v if v is not None else "").replace("\r", "").replace("\n", "").strip()
        if not clean_k or clean_k.lower() in _BLOCKED_TRANSPORT_HEADERS:
            continue
        for existing in list(headers.keys()):
            if existing.lower() == clean_k.lower():
                del headers[existing]
        headers[clean_k] = clean_v
    return headers


def estimate_async_reserve_cny(
    pm: ProviderModel,
    req_dump: dict[str, Any],
    billing_metrics: dict[str, Any],
    exec_cfg: dict[str, Any],
) -> float:
    """Compute pre-authorization reserve amount for an async multimodal task."""
    if getattr(pm, "is_always_free", False):
        return 0.0
    breakdown = calculate_model_cost(
        pm=pm,
        prompt_tokens=0,
        completion_tokens=0,
        billing_metrics=billing_metrics,
        request_data=req_dump,
        response_data={},
    )
    estimated = max(0.0, float(breakdown.cost_cny or 0.0))
    min_reserve = max(0.0, float(exec_cfg.get("min_async_reserve_cny", 0.5) or 0.0))
    if estimated <= 0.0:
        return round(max(estimated, min_reserve), 6)
    return round(estimated, 6)


async def _atomic_reserve_app_budget(db: AsyncSession, app_key_id: int, amount: float) -> bool:
    """Atomically increment VirtualKey.reserved_cny only when used_cny + reserved_cny + amount <= budget_cny."""
    if amount <= 0.0:
        return True
    res = await db.execute(
        update(VirtualKey)
        .where(
            VirtualKey.id == app_key_id,
            or_(
                VirtualKey.budget_cny <= 0.0,
                VirtualKey.used_cny + func.coalesce(VirtualKey.reserved_cny, 0.0) + amount <= VirtualKey.budget_cny,
            ),
        )
        .values(reserved_cny=func.coalesce(VirtualKey.reserved_cny, 0.0) + amount)
        .execution_options(synchronize_session=False)
    )
    await db.commit()
    return (res.rowcount or 0) == 1


async def _atomic_refund_app_reserve(db: AsyncSession, app_key_id: int, amount: float) -> None:
    """Atomically release a previously reserved amount back to VirtualKey (clamped at 0.0)."""
    if amount <= 0.0:
        return
    await db.execute(
        update(VirtualKey)
        .where(VirtualKey.id == app_key_id)
        .values(
            reserved_cny=case(
                (func.coalesce(VirtualKey.reserved_cny, 0.0) - amount < 0.0, 0.0),
                else_=func.coalesce(VirtualKey.reserved_cny, 0.0) - amount,
            )
        )
        .execution_options(synchronize_session=False)
    )
    await db.commit()


async def _shielded_refund_app_reserve(app_key_id: int, amount: float) -> None:
    """Refund reserved_cny in a fresh shielded DB session so CancelledError or broken txn cannot leak budget."""
    if amount <= 0.0:
        return

    async def _do_refund() -> None:
        async with AsyncSessionLocal() as refund_db:
            await _atomic_refund_app_reserve(refund_db, app_key_id, amount)

    try:
        await asyncio.shield(asyncio.create_task(_do_refund()))
    except Exception as exc:
        logger.error(
            "[OmniGate AsyncTask] Failed shielded refund app_key_id=%s amount=%.6f: %s",
            app_key_id,
            amount,
            exc,
        )


async def _update_nonterminal_task_poll(
    db: AsyncSession,
    task: GatewayTask,
    **values: Any,
) -> bool:
    """
    Guarded SQL UPDATE for non-terminal poll progress (B-04).
    Only updates rows where `finished_at IS NULL AND status IN ('queued', 'running')`,
    so a concurrent cancel/settle can NEVER be overwritten back to 'running'.
    """
    res = await db.execute(
        update(GatewayTask)
        .where(
            GatewayTask.id == task.id,
            GatewayTask.finished_at.is_(None),
            GatewayTask.status.in_(["queued", "running"]),
        )
        .values(**values)
        .execution_options(synchronize_session=False)
    )
    await db.commit()
    await db.refresh(task)
    return (res.rowcount or 0) == 1


def _extract_exec_cfg_from_task(task: GatewayTask) -> dict[str, Any]:
    snap = _safe_json_loads(task.request_snapshot_json, {})
    if isinstance(snap, dict) and isinstance(snap.get("_exec_cfg"), dict):
        return merge_preset_execution_config(snap["_exec_cfg"])
    if task.protocol_preset:
        return merge_preset_execution_config({"execution_mode": "async", "protocol_preset": task.protocol_preset})
    return merge_preset_execution_config({"execution_mode": "async"})


def _task_self_links(task: GatewayTask) -> tuple[str, str]:
    cap = (task.capability or "videos").strip().lower()
    if cap == "videos":
        base = f"/v1/videos/generations/{task.task_id}"
    else:
        base = f"/v1/tasks/{task.task_id}"
    return base, base


def format_gateway_task_response(
    task: GatewayTask,
    *,
    exec_cfg: dict[str, Any] | None = None,
    force_normalized: bool = False,
) -> dict[str, Any]:
    """Format a GatewayTask for proxy responses (`normalized` envelope or `passthrough` with rewritten task_id)."""
    cfg = exec_cfg if isinstance(exec_cfg, dict) else _extract_exec_cfg_from_task(task)
    response_mode = str(cfg.get("response_mode") or "normalized").strip().lower()
    result_payload = _safe_json_loads(task.result_payload_json, {})
    snap = _safe_json_loads(task.request_snapshot_json, {})
    req_body = snap.get("request") if isinstance(snap, dict) and isinstance(snap.get("request"), dict) else {}

    if not force_normalized and response_mode == "passthrough" and isinstance(result_payload, dict) and result_payload:
        ext_cfg = cfg.get("extractors") if isinstance(cfg.get("extractors"), dict) else DEFAULT_EXTRACTORS
        tid_paths = ext_cfg.get("task_id") if isinstance(ext_cfg.get("task_id"), list) else DEFAULT_EXTRACTORS["task_id"]
        return rewrite_task_id_in_payload(result_payload, task.task_id, tid_paths)

    extracted = extract_async_fields(result_payload if isinstance(result_payload, dict) else {}, cfg, request_json=req_body)
    usage: dict[str, Any] = {}
    if isinstance(result_payload, dict) and isinstance(result_payload.get("usage"), dict):
        usage = dict(result_payload["usage"])
    if extracted.get("video_tokens") is not None and "video_tokens" not in usage:
        usage["video_tokens"] = extracted["video_tokens"]
    poll_url, cancel_url = _task_self_links(task)

    return {
        "id": task.task_id,
        "task_id": task.task_id,
        "object": "video.task",
        "request_id": task.request_id,
        "capability": task.capability,
        "model": task.logical_model,
        "status": task.status,
        "upstream_status": task.upstream_status,
        "progress": int(task.progress or 0),
        "poll_url": poll_url,
        "cancel_url": cancel_url,
        "billing_status": task.billing_status,
        "reserved_cny": round(float(task.reserved_cny or 0.0), 6),
        "final_cost_cny": round(float(task.final_cost_cny or 0.0), 6),
        "cost_cny": round(float(task.final_cost_cny or 0.0), 6),
        "output": {
            "video_url": extracted.get("video_url") or "",
            "file_id": extracted.get("file_id") or "",
            "resolution": extracted.get("resolution") or "",
            "duration": extracted.get("duration_sec"),
        },
        "usage": usage,
        "error": {"message": task.error_message} if task.error_message else None,
        "created_at": task.created_at.isoformat() if task.created_at else None,
        "updated_at": task.updated_at.isoformat() if task.updated_at else None,
        "finished_at": task.finished_at.isoformat() if task.finished_at else None,
        "upstream_raw": result_payload if isinstance(result_payload, dict) else {},
    }


def serialize_gateway_task_admin(task: GatewayTask, *, app_name: str = "") -> dict[str, Any]:
    """Full admin-console serialization for `/api/async-tasks`."""
    base = format_gateway_task_response(task, force_normalized=True)
    breakdown = _safe_json_loads(task.billing_breakdown_json, {})
    return {
        **base,
        "db_id": task.id,
        "app_key_id": task.app_key_id,
        "app_name": app_name,
        "department": task.department or "默认部门",
        "caller_user": task.caller_user or "",
        "cost_tags": [t for t in (task.cost_tags or "").split(",") if t],
        "provider_id": task.provider_id,
        "provider_model_id": task.provider_model_id,
        "provider_key_id": task.provider_key_id,
        "provider_name": task.provider_name,
        "provider_key_label": task.provider_key_label,
        "protocol_preset": task.protocol_preset,
        "upstream_task_id": task.upstream_task_id,
        "upstream_poll_method": task.upstream_poll_method,
        "upstream_poll_url": task.upstream_poll_url,
        "upstream_cancel_method": task.upstream_cancel_method,
        "upstream_cancel_url": task.upstream_cancel_url,
        "upstream_content_url": task.upstream_content_url,
        "error_message": task.error_message or "",
        "billing_breakdown": breakdown if isinstance(breakdown, dict) else {},
        "poll_attempts": int(task.poll_attempts or 0),
        "last_polled_at": task.last_polled_at.isoformat() if task.last_polled_at else None,
        "next_poll_at": task.next_poll_at.isoformat() if task.next_poll_at else None,
        "expires_at": task.expires_at.isoformat() if task.expires_at else None,
    }


def _build_billing_breakdown_payload(breakdown: Any, final_cost_cny: float) -> dict[str, Any]:
    compact_metrics: dict[str, Any] = {}
    for mk, mv in (breakdown.extracted_metrics or {}).items():
        if isinstance(mv, (int, float, bool)):
            compact_metrics[str(mk)[:64]] = mv
        elif isinstance(mv, str):
            compact_metrics[str(mk)[:64]] = mv[:120]
    return {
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
        "free_tokens_consumed": int(breakdown.free_tokens_consumed or 0),
        "billable_prompt_tokens": int(breakdown.billable_prompt_tokens or 0),
        "billable_cached_tokens": int(breakdown.billable_cached_tokens or 0),
        "billable_completion_tokens": int(breakdown.billable_completion_tokens or 0),
        "cost_cny": round(float(final_cost_cny or 0.0), 6),
        "summary": (breakdown.summary or "")[:240],
    }


async def settle_gateway_task_once(
    db: AsyncSession,
    task: GatewayTask,
    terminal_status: str,
    upstream_json: dict[str, Any] | None = None,
    error_msg: str = "",
    *,
    increment_poll: bool = False,
) -> bool:
    """
    Exactly-once CAS terminal settlement for an async GatewayTask.
    - Computes final cost on `succeeded` (or 0.0 on `failed`/`canceled`/`expired`).
    - Executes atomic conditional UPDATE on `gateway_tasks` (`billing_status IN ('reserved','unbilled') AND finished_at IS NULL`).
    - ONLY when `rowcount == 1`: releases `VirtualKey.reserved_cny`, charges `VirtualKey.used_cny`,
      updates `DepartmentBudget` & `EndUserQuota`, and backfills the original `AuditLog` + billing breakdown.
    """
    if terminal_status not in TERMINAL_TASK_STATUSES:
        raise ValueError(f"Invalid terminal status: {terminal_status}")

    now = _utc_now()
    snap = _safe_json_loads(task.request_snapshot_json, {})
    req_body = snap.get("request") if isinstance(snap, dict) and isinstance(snap.get("request"), dict) else {}
    base_metrics = snap.get("billing_metrics") if isinstance(snap, dict) and isinstance(snap.get("billing_metrics"), dict) else {}
    exec_cfg = _extract_exec_cfg_from_task(task)
    payload_dict = upstream_json if isinstance(upstream_json, dict) else {}
    extracted = extract_async_fields(payload_dict, exec_cfg, request_json=req_body)

    final_cost_cny = 0.0
    billing_breakdown_dict: dict[str, Any] = {}
    prompt_tokens = 0
    completion_tokens = 0

    if terminal_status == "succeeded":
        merged_metrics: dict[str, Any] = dict(base_metrics)
        v_meta = payload_dict.get("video_meta") if isinstance(payload_dict.get("video_meta"), dict) else {}
        res_val = v_meta.get("resolution") or extracted.get("resolution") or merged_metrics.get("resolution") or "720p"
        merged_metrics["resolution"] = str(res_val).strip().lower()
        dur_val = v_meta.get("duration") if v_meta.get("duration") is not None else extracted.get("duration_sec")
        if dur_val is not None:
            try:
                merged_metrics["duration_sec"] = float(dur_val)
            except (TypeError, ValueError):
                pass
        usage = payload_dict.get("usage") if isinstance(payload_dict.get("usage"), dict) else {}
        v_tok = extracted.get("video_tokens")
        if v_tok is None:
            v_tok = usage.get("video_tokens") or usage.get("total_tokens")
        try:
            v_tok_int = int(v_tok) if v_tok is not None else 0
        except (TypeError, ValueError):
            v_tok_int = 0
        if v_tok_int > 0:
            merged_metrics["video_tokens"] = v_tok_int
        prompt_text = str(req_body.get("prompt") or "")
        prompt_tokens = int(usage.get("prompt_tokens") or (max(1, len(prompt_text) // 2) if prompt_text else 0))
        completion_tokens = int(usage.get("completion_tokens") or v_tok_int or 0)

        pm = await db.get(ProviderModel, task.provider_model_id) if task.provider_model_id is not None else None
        if pm is not None:
            breakdown = calculate_model_cost(
                pm=pm,
                prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
                billing_metrics=merged_metrics,
                request_data=req_body,
                response_data=payload_dict,
            )
            final_cost_cny = round(max(0.0, float(breakdown.cost_cny or 0.0)), 6)
            billing_breakdown_dict = _build_billing_breakdown_payload(breakdown, final_cost_cny)
        else:
            final_cost_cny = 0.0
            billing_breakdown_dict = {
                "source": "recorded",
                "billing_mode": "async_fallback",
                "cost_cny": 0.0,
                "summary": "模型配置已删除（¥0）",
            }
        new_billing_status = "settled"
    else:
        final_cost_cny = 0.0
        new_billing_status = "refunded" if float(task.reserved_cny or 0.0) > 0.0 else "unbilled"
        billing_breakdown_dict = {
            "source": "recorded",
            "billing_mode": "async_refund",
            "cost_cny": 0.0,
            "reserved_refunded_cny": round(float(task.reserved_cny or 0.0), 6),
            "summary": f"异步任务终态 {terminal_status}，释放预扣 ¥{float(task.reserved_cny or 0.0):.6f}（¥0）",
        }

    # Snapshot immutable task attributes BEFORE bulk SQL update
    task_db_id = task.id
    task_app_key_id = task.app_key_id
    task_reserved = max(0.0, float(task.reserved_cny or 0.0))
    task_department = task.department or ""
    task_caller_user = task.caller_user or ""
    task_request_id = task.request_id
    task_created_utc = _as_utc(task.created_at) or now
    next_upstream_status = (extracted.get("raw_status") or terminal_status)[:64]
    next_progress = 100 if terminal_status == "succeeded" else int(extracted.get("progress") or task.progress or 0)
    next_result_json = (
        json.dumps(payload_dict, ensure_ascii=False)
        if payload_dict
        else (task.result_payload_json or "{}")
    )
    final_error = (error_msg or extracted.get("error_message") or "")[:512]

    cas_values: dict[str, Any] = {
        "status": terminal_status,
        "upstream_status": next_upstream_status,
        "progress": next_progress,
        "billing_status": new_billing_status,
        "final_cost_cny": final_cost_cny,
        "billing_breakdown_json": json.dumps(billing_breakdown_dict, ensure_ascii=False),
        "result_payload_json": next_result_json,
        "error_message": final_error,
        "finished_at": now,
        "updated_at": now,
        "lease_owner": "",
        "lease_until": None,
        "next_poll_at": None,
    }
    if increment_poll:
        cas_values["poll_attempts"] = func.coalesce(GatewayTask.poll_attempts, 0) + 1
        cas_values["last_polled_at"] = now

    cas_res = await db.execute(
        update(GatewayTask)
        .where(
            GatewayTask.id == task_db_id,
            GatewayTask.billing_status.in_(["reserved", "unbilled"]),
            GatewayTask.finished_at.is_(None),
        )
        .values(**cas_values)
        .execution_options(synchronize_session=False)
    )
    if (cas_res.rowcount or 0) != 1:
        await db.rollback()
        await db.refresh(task)
        return False

    # Atomically release reserved_cny and charge final_cost_cny on VirtualKey
    await db.execute(
        update(VirtualKey)
        .where(VirtualKey.id == task_app_key_id)
        .values(
            reserved_cny=case(
                (func.coalesce(VirtualKey.reserved_cny, 0.0) - task_reserved < 0.0, 0.0),
                else_=func.coalesce(VirtualKey.reserved_cny, 0.0) - task_reserved,
            ),
            used_cny=VirtualKey.used_cny + final_cost_cny,
        )
        .execution_options(synchronize_session=False)
    )

    if final_cost_cny > 0.0:
        await deduct_department_budget(db, task_department, final_cost_cny)
        await deduct_end_user_quota(db, task_caller_user, final_cost_cny)

    # Backfill original AuditLog row (same request_id)
    audit_row = (
        await db.execute(select(AuditLog).where(AuditLog.request_id == task_request_id).limit(1))
    ).scalar_one_or_none()
    if audit_row is not None:
        elapsed_ms = max(1, int((now - task_created_utc).total_seconds() * 1000))
        task_phase = "async_settled" if terminal_status == "succeeded" else f"async_{terminal_status}"
        status_code = 200 if terminal_status == "succeeded" else (499 if terminal_status == "canceled" else 502)

        existing_traces = (await log_storage.load_audit_traces([audit_row])).get(audit_row.request_id, [])
        existing_payload = await log_storage.load_audit_payload(audit_row)
        trace_list = list(existing_traces) if isinstance(existing_traces, list) else []
        trace_list.append(
            {
                "plugin": "async_task_settlement",
                "priority": 95,
                "phase": "post",
                "status": "ok" if terminal_status == "succeeded" else "warn",
                "detail": f"异步任务终态 {terminal_status} · 结算 ¥{final_cost_cny:.6f}（释放预扣 ¥{task_reserved:.6f}）",
                "duration_ms": float(elapsed_ms),
            }
        )
        replay_json = json.dumps(existing_payload, ensure_ascii=False) if isinstance(existing_payload, dict) else ""
        artifacts = await log_storage.write_audit_artifacts(
            request_id=audit_row.request_id,
            plugin_trace=trace_list,
            replay_payload_json=replay_json,
            billing_breakdown=billing_breakdown_dict,
            meta={
                "logical_model": audit_row.logical_model,
                "provider_name": audit_row.provider_name,
                "status_code": status_code,
                "tags": [t for t in (audit_row.tags or "").split(",") if t],
                "department": audit_row.department,
                "caller_user": audit_row.caller_user,
                "prompt_preview": audit_row.prompt_preview,
                "async_task_id": task.task_id,
                "task_phase": task_phase,
            },
        )
        audit_row.task_phase = task_phase
        audit_row.status_code = status_code
        audit_row.cost_cny = final_cost_cny
        audit_row.total_ms = elapsed_ms
        audit_row.prompt_tokens = prompt_tokens
        audit_row.completion_tokens = completion_tokens
        audit_row.request_payload_json = artifacts.inline_payload_json
        audit_row.payload_uri = artifacts.payload_uri
        audit_row.plugin_trace_json = artifacts.inline_trace_json
        audit_row.trace_ref = artifacts.trace_ref

    await db.commit()
    await db.refresh(task)
    return True


async def submit_async_video_task(
    ctx: PluginContext,
    req_dump: dict[str, Any],
    *,
    wait_override: bool | None = None,
    wait_timeout_override: float | None = None,
    force_async_header: bool = False,
) -> tuple[int, dict[str, Any], dict[str, str]]:
    """
    Submit an asynchronous multimodal video task with two-phase budget reservation,
    pinned upstream poll/cancel URLs, audit log creation, and optional bounded Sync-over-Async wait.
    """
    if ctx.db is None or ctx.key_record is None:
        raise PluginBlockError(500, "gateway_state_error", "请求上下文缺少数据库或应用鉴权信息", "async_task")

    candidates = ctx.route_candidates or ([ctx.selected_candidate] if ctx.selected_candidate else [])
    if not candidates:
        raise UpstreamError(503, f"模型 {ctx.logical_model} 无可用路由候选", "gateway")

    # Snapshot key & context fields before any commit expires ORM objects
    app_key_id = int(ctx.key_record.id)
    app_key_name = str(ctx.key_record.name or "")
    key_masked = (getattr(ctx.key_record, "key_masked", "") or "") or mask_app_key(ctx.api_key)
    key_department = (getattr(ctx.key_record, "department", "") or "").strip() or "默认部门"
    caller_user = (ctx.caller_user or "")[:120]
    caller_trace_id = (ctx.caller_trace_id or "")[:120]
    cost_tags = (ctx.cost_tags or "")[:255]
    request_id = ctx.request_id
    logical_model = ctx.logical_model
    db = ctx.db

    last_err: Exception | None = None
    for cand in candidates:
        ctx.selected_candidate = cand
        provider = cand.provider
        pm = cand.provider_model
        adapter = provider_registry.get(provider.adapter_type)
        raw_exec_cfg = parse_execution_config(getattr(pm, "execution_config_json", None))
        exec_cfg = merge_preset_execution_config({**raw_exec_cfg, "execution_mode": "async"})

        # Snapshot provider & model fields before any DB commit
        provider_id = int(provider.id)
        provider_name = str(provider.name or "")
        provider_adapter_type = str(provider.adapter_type or "custom_openai")
        provider_timeout = int(provider.timeout_sec or 30)
        pm_id = int(pm.id)
        upstream_model = str(pm.upstream_model or pm.model_name)
        pm_ep_override = str(getattr(pm, "upstream_endpoint_override", "") or "")
        provider_key_id = int(cand.api_key_record.id) if cand.api_key_record is not None else None
        key_label = cand.key_label
        api_key_secret = cand.api_key_secret
        is_mock = adapter.is_mock_mode(provider)
        bk = breaker_key_for_api_key(provider_name, key_label)

        # 1. Build & validate submit URL BEFORE reserving pre-auth budget (B-03)
        submit_cfg = exec_cfg.get("submit") if isinstance(exec_cfg.get("submit"), dict) else {}
        submit_method = str(submit_cfg.get("method") or "POST").strip().upper()
        submit_url_tpl = str(submit_cfg.get("url") or "").strip() or pm_ep_override
        try:
            if submit_url_tpl:
                submit_url = resolve_lifecycle_url(
                    adapter,
                    provider,
                    submit_url_tpl,
                    "videos",
                    upstream_model=upstream_model,
                    allow_task_placeholders=False,
                )
            else:
                submit_url = adapter.resolve_endpoint(provider, "videos", upstream_model, model_override=pm_ep_override)
        except ValueError as exc:
            raise UpstreamError(400, f"异步任务提交地址模板无效：{exc}", cand.display_target, non_retryable=True) from exc

        if not is_mock:
            try:
                await validate_upstream_base_url_async(submit_url, provider_adapter_type)
            except HTTPException as exc:
                raise UpstreamError(403, str(exc.detail), cand.display_target, non_retryable=True) from exc

        # 2. Estimate & atomically reserve pre-auth budget
        reserve_cny = estimate_async_reserve_cny(pm, req_dump, ctx.billing_metrics, exec_cfg)
        reserved_ok = await _atomic_reserve_app_budget(db, app_key_id, reserve_cny)
        if not reserved_ok:
            raise PluginBlockError(
                402,
                "budget_exceeded",
                f"应用「{app_key_name}」可用预算不足以预冻结异步任务费用（需预冻结 ¥{reserve_cny:.4f}）",
                "auth_quota",
            )

        # Guarantee atomic refund on ANY post-reserve failure/CancelledError/commit error before GatewayTask persists
        reserved_active = reserve_cny > 0.0
        upstream_payload = {k: v for k, v in req_dump.items() if k not in _GATEWAY_CONTROL_KEYS}
        if exec_cfg.get("omit_model_field"):
            upstream_payload.pop("model", None)
        else:
            upstream_payload["model"] = upstream_model

        t0 = time.monotonic()
        submit_resp_json: dict[str, Any] = {}
        try:
            if is_mock:
                mock_up_id = f"mock_up_{uuid.uuid4().hex[:16]}"
                submit_resp_json = {
                    "task_id": mock_up_id,
                    "id": mock_up_id,
                    "status": "queued",
                    "model": upstream_model,
                    "created": int(time.time()),
                }
            else:
                headers = _merge_stage_headers(
                    adapter.build_headers(provider, api_key_secret),
                    submit_cfg.get("headers"),
                )
                try:
                    resp = await get_http_client().request(
                        submit_method,
                        submit_url,
                        headers=headers,
                        json=upstream_payload,
                        timeout=httpx.Timeout(provider_timeout),
                        follow_redirects=False,
                    )
                    if resp.status_code >= 400:
                        await _atomic_refund_app_reserve(db, app_key_id, reserve_cny)
                        reserved_active = False
                        if resp.status_code >= 500 or resp.status_code == 429:
                            circuit_breakers.record_failure(bk)
                            adaptive_router.record_outcome(pm_id, (time.monotonic() - t0) * 1000, False)
                        last_err = UpstreamError(resp.status_code, resp.text[:300], cand.display_target)
                        continue
                    parsed_json = resp.json()
                    if not isinstance(parsed_json, dict):
                        raise ValueError("上游提交接口未返回 JSON 对象")
                    submit_resp_json = parsed_json
                except (httpx.HTTPError, ValueError) as exc:
                    await _atomic_refund_app_reserve(db, app_key_id, reserve_cny)
                    reserved_active = False
                    circuit_breakers.record_failure(bk)
                    adaptive_router.record_outcome(pm_id, (time.monotonic() - t0) * 1000, False)
                    last_err = UpstreamError(502, f"上游异步任务提交异常: {exc}", cand.display_target)
                    continue

            # 3. Extract upstream task_id & resolve pinned lifecycle URLs
            extracted = extract_async_fields(submit_resp_json, exec_cfg, request_json=req_dump)
            upstream_task_id = extracted.get("task_id") or ""
            if not upstream_task_id:
                await _atomic_refund_app_reserve(db, app_key_id, reserve_cny)
                reserved_active = False
                last_err = UpstreamError(502, "上游异步提交响应中未能提取 task_id", cand.display_target)
                continue

            try:
                safe_encode_task_id(upstream_task_id)
            except ValueError as exc:
                raise UpstreamError(502, f"上游返回了不安全的 task_id：{exc}", cand.display_target, non_retryable=True) from exc

            poll_cfg = exec_cfg.get("poll") if isinstance(exec_cfg.get("poll"), dict) else {}
            cancel_cfg = exec_cfg.get("cancel") if isinstance(exec_cfg.get("cancel"), dict) else {}
            content_cfg = exec_cfg.get("content") if isinstance(exec_cfg.get("content"), dict) else {}

            poll_method = str(poll_cfg.get("method") or "GET").strip().upper()
            poll_url_resolved = ""
            dynamic_poll_raw = extracted.get("poll_url") or ""
            if dynamic_poll_raw:
                try:
                    dyn_safe = resolve_safe_dynamic_poll_url(dynamic_poll_raw, provider)
                    if dyn_safe:
                        if not is_mock:
                            await validate_upstream_base_url_async(dyn_safe, provider_adapter_type)
                        poll_url_resolved = dyn_safe
                except (ValueError, HTTPException) as exc:
                    logger.warning(
                        "[OmniGate AsyncTask] Rejected unsafe dynamic poll_url from %s: %s",
                        provider_name,
                        exc,
                    )
            if not poll_url_resolved:
                poll_tpl = str(poll_cfg.get("url") or "").strip()
                if poll_tpl:
                    poll_url_resolved = resolve_lifecycle_url(
                        adapter,
                        provider,
                        poll_tpl,
                        "videos",
                        upstream_model=upstream_model,
                        task_id=upstream_task_id,
                        allow_task_placeholders=True,
                    )
                    if not is_mock:
                        try:
                            await validate_upstream_base_url_async(poll_url_resolved, provider_adapter_type)
                        except HTTPException as exc:
                            raise UpstreamError(403, str(exc.detail), cand.display_target, non_retryable=True) from exc

            poll_body_rendered = render_body_template(
                poll_cfg.get("body_template"),
                {"task_id": upstream_task_id, "model": upstream_model},
            )
            poll_body_json = json.dumps(poll_body_rendered, ensure_ascii=False) if poll_body_rendered is not None else ""

            cancel_method = str(cancel_cfg.get("method") or "POST").strip().upper()
            cancel_url_resolved = ""
            cancel_tpl = str(cancel_cfg.get("url") or "").strip()
            if cancel_tpl:
                cancel_url_resolved = resolve_lifecycle_url(
                    adapter,
                    provider,
                    cancel_tpl,
                    "videos",
                    upstream_model=upstream_model,
                    task_id=upstream_task_id,
                    allow_task_placeholders=True,
                )

            content_url_resolved = ""
            content_tpl = str(content_cfg.get("url") or "").strip()
            if content_tpl:
                if "{file_id}" in content_tpl:
                    # Keep {file_id} placeholder until poll returns file_id
                    content_url_resolved = content_tpl.replace("{task_id}", safe_encode_task_id(upstream_task_id))
                else:
                    content_url_resolved = resolve_lifecycle_url(
                        adapter,
                        provider,
                        content_tpl,
                        "videos",
                        upstream_model=upstream_model,
                        task_id=upstream_task_id,
                        allow_task_placeholders=True,
                    )

            # 4. Persist GatewayTask + pending AuditLog
            now = _utc_now()
            task_id = f"og_task_{uuid.uuid4().hex[:24]}"
            task_ttl_sec = max(60, int(exec_cfg.get("task_ttl_sec", 86400) or 86400))
            initial_status = extracted.get("status") if extracted.get("status") in {"queued", "running"} else "queued"
            snapshot_obj = {
                "request": {k: v for k, v in req_dump.items() if k not in _GATEWAY_CONTROL_KEYS},
                "billing_metrics": dict(ctx.billing_metrics),
                "_exec_cfg": exec_cfg,
                "_upstream_model": upstream_model,
            }
            gw_task = GatewayTask(
                task_id=task_id,
                request_id=request_id,
                capability="videos",
                app_key_id=app_key_id,
                department=key_department,
                caller_user=caller_user,
                cost_tags=cost_tags,
                logical_model=logical_model[:120],
                provider_id=provider_id,
                provider_model_id=pm_id,
                provider_key_id=provider_key_id,
                provider_name=provider_name[:100],
                provider_key_label=key_label[:80],
                protocol_preset=str(exec_cfg.get("protocol_preset") or "")[:64],
                upstream_task_id=upstream_task_id[:200],
                upstream_poll_method=poll_method[:12],
                upstream_poll_url=poll_url_resolved[:600],
                upstream_poll_headers_json=json.dumps(poll_cfg.get("headers") or {}, ensure_ascii=False),
                upstream_poll_body_json=poll_body_json,
                upstream_cancel_method=cancel_method[:12],
                upstream_cancel_url=cancel_url_resolved[:600],
                upstream_content_url=content_url_resolved[:600],
                status=initial_status,
                upstream_status=(extracted.get("raw_status") or initial_status)[:64],
                progress=int(extracted.get("progress") or 0),
                billing_status="reserved" if reserve_cny > 0.0 else "unbilled",
                reserved_cny=reserve_cny,
                final_cost_cny=0.0,
                billing_breakdown_json="{}",
                request_snapshot_json=json.dumps(snapshot_obj, ensure_ascii=False),
                result_payload_json=json.dumps(submit_resp_json, ensure_ascii=False),
                error_message="",
                poll_attempts=0,
                last_polled_at=None,
                next_poll_at=now + timedelta(seconds=_ACTIVE_CLIENT_RECONCILE_DEFER_SEC),
                expires_at=now + timedelta(seconds=task_ttl_sec),
            )
            db.add(gw_task)

            prompt_preview = replay_capture.sanitize_text(str(req_dump.get("prompt") or ""))[:220]
            audit_tags = list(ctx.tags)
            for t in ("videos", "async_task"):
                if t not in audit_tags:
                    audit_tags.append(t)
            trace_snapshot = [t.to_dict() for t in ctx.plugin_trace]
            trace_snapshot.append(
                {
                    "plugin": "async_task_submit",
                    "priority": 90,
                    "phase": "post",
                    "status": "ok",
                    "detail": f"异步任务已创建 {task_id}（预冻结 ¥{reserve_cny:.6f}）",
                    "duration_ms": round((time.monotonic() - t0) * 1000, 2),
                }
            )
            submit_ms = max(1, int((time.monotonic() - ctx.started_at) * 1000))
            artifacts = await log_storage.write_audit_artifacts(
                request_id=request_id,
                plugin_trace=trace_snapshot,
                replay_payload_json=replay_capture.build_snapshot_json(ctx),
                meta={
                    "logical_model": logical_model[:120],
                    "provider_name": provider_name[:100],
                    "status_code": 202,
                    "tags": audit_tags,
                    "department": key_department,
                    "caller_user": caller_user,
                    "prompt_preview": prompt_preview,
                    "async_task_id": task_id,
                    "task_phase": "async_pending",
                },
            )
            db.add(
                AuditLog(
                    request_id=request_id,
                    key_value=key_masked,
                    logical_model=logical_model[:120],
                    provider_name=provider_name[:100],
                    provider_key_label=key_label[:80],
                    status_code=202,
                    tags=",".join(audit_tags)[:255],
                    ttft_ms=submit_ms,
                    total_ms=submit_ms,
                    prompt_tokens=0,
                    completion_tokens=0,
                    cost_cny=0.0,
                    department=key_department,
                    caller_user=caller_user,
                    caller_trace_id=caller_trace_id,
                    cost_tags=cost_tags,
                    prompt_preview=prompt_preview,
                    request_payload_json=artifacts.inline_payload_json,
                    plugin_trace_json=artifacts.inline_trace_json,
                    payload_uri=artifacts.payload_uri,
                    trace_ref=artifacts.trace_ref,
                    async_task_id=task_id,
                    task_phase="async_pending",
                )
            )
            await db.commit()
            reserved_active = False
            await db.refresh(gw_task)
            circuit_breakers.record_success(bk)
        except BaseException:
            if reserved_active:
                reserved_active = False
                try:
                    await db.rollback()
                except Exception:
                    pass
                await _shielded_refund_app_reserve(app_key_id, reserve_cny)
            raise

        # If upstream already returned a terminal status directly on submit, settle immediately
        if extracted.get("status") in TERMINAL_TASK_STATUSES:
            await settle_gateway_task_once(
                db,
                gw_task,
                extracted["status"],
                submit_resp_json,
                error_msg=extracted.get("error_message") or "",
            )
            auth_quota_plugin.release_for_ctx(ctx)
            payload_out = format_gateway_task_response(gw_task, exec_cfg=exec_cfg)
            return (
                200,
                payload_out,
                {"X-OmniGate-Request-Id": request_id, "X-OmniGate-Task-Id": task_id},
            )

        # Release short-lived request concurrency/in-flight slot BEFORE any Sync-over-Async wait
        auth_quota_plugin.release_for_ctx(ctx)

        # Determine effective wait mode
        effective_wait_mode = str(exec_cfg.get("wait_mode") or "async_only").strip().lower()
        if force_async_header or wait_override is False:
            effective_wait_mode = "async_only"
        elif wait_override is True:
            effective_wait_mode = "sync_wait"

        if effective_wait_mode == "sync_wait":
            cfg_timeout = float(exec_cfg.get("sync_wait_timeout_sec", 30) or 30)
            max_wait = min(
                float(wait_timeout_override) if wait_timeout_override is not None else cfg_timeout,
                cfg_timeout,
                60.0,
            )
            max_wait = max(0.2, max_wait)
            poll_interval = 0.05 if is_mock else max(1.0, float(exec_cfg.get("poll_interval_sec", 2) or 2))
            deadline = time.monotonic() + max_wait

            while time.monotonic() < deadline:
                sleep_for = min(poll_interval, max(0.01, deadline - time.monotonic()))
                await asyncio.sleep(sleep_for)
                async with AsyncSessionLocal() as poll_db:
                    polled_task = (
                        await poll_db.execute(
                            select(GatewayTask).where(
                                GatewayTask.task_id == task_id,
                                GatewayTask.app_key_id == app_key_id,
                            )
                        )
                    ).scalar_one_or_none()
                    if polled_task is None:
                        break
                    polled_payload = await poll_gateway_task(
                        poll_db,
                        task_id,
                        app_key_id=app_key_id,
                        force_upstream=True,
                    )
                    # Check terminal status from DB
                    refreshed = (
                        await poll_db.execute(select(GatewayTask).where(GatewayTask.task_id == task_id))
                    ).scalar_one_or_none()
                    if refreshed is not None and refreshed.status in TERMINAL_TASK_STATUSES:
                        return (
                            200,
                            polled_payload,
                            {"X-OmniGate-Request-Id": request_id, "X-OmniGate-Task-Id": task_id},
                        )

            # Sync wait window expired -> cleanly fall back to 202 Accepted async envelope
            async with AsyncSessionLocal() as final_db:
                latest = (
                    await final_db.execute(select(GatewayTask).where(GatewayTask.task_id == task_id))
                ).scalar_one_or_none()
                target_task = latest or gw_task
                out_payload = format_gateway_task_response(target_task, exec_cfg=exec_cfg)
            self_poll_url, self_cancel_url = _task_self_links(gw_task)
            retry_after_sec = str(max(1, int(exec_cfg.get("poll_interval_sec", 3) or 3)))
            return (
                202,
                out_payload,
                {
                    "X-OmniGate-Request-Id": request_id,
                    "X-OmniGate-Task-Id": task_id,
                    "X-OmniGate-Fallback-Async": "true",
                    "Location": self_poll_url,
                    "Retry-After": retry_after_sec,
                    "X-OmniGate-Poll-Url": self_poll_url,
                    "X-OmniGate-Cancel-Url": self_cancel_url,
                },
            )

        out_payload = format_gateway_task_response(gw_task, exec_cfg=exec_cfg)
        self_poll_url, self_cancel_url = _task_self_links(gw_task)
        retry_after_sec = str(max(1, int(exec_cfg.get("poll_interval_sec", 3) or 3)))
        return (
            202,
            out_payload,
            {
                "X-OmniGate-Request-Id": request_id,
                "X-OmniGate-Task-Id": task_id,
                "Location": self_poll_url,
                "Retry-After": retry_after_sec,
                "X-OmniGate-Poll-Url": self_poll_url,
                "X-OmniGate-Cancel-Url": self_cancel_url,
            },
        )

    raise last_err or UpstreamError(502, "所有上游异步视频生成渠道均失败", "gateway")


async def poll_gateway_task(
    db: AsyncSession,
    task_id: str,
    *,
    app_key_id: int | None = None,
    force_upstream: bool = False,
    is_admin: bool = False,
) -> dict[str, Any]:
    """
    Poll a GatewayTask by task_id with IDOR isolation, terminal caching, poll throttling,
    pinned Provider/Key upstream query (no RouterFallbackPlugin), and atomic terminal settlement.
    """
    stmt = select(GatewayTask).where(GatewayTask.task_id == task_id)
    if not is_admin:
        if app_key_id is None:
            raise HTTPException(status_code=401, detail="缺少有效的应用 App Key")
        stmt = stmt.where(GatewayTask.app_key_id == app_key_id)
    task = (await db.execute(stmt)).scalar_one_or_none()
    if task is None:
        raise HTTPException(status_code=404, detail="异步任务不存在或无权访问")

    exec_cfg = _extract_exec_cfg_from_task(task)
    if task.status in TERMINAL_TASK_STATUSES:
        return format_gateway_task_response(task, exec_cfg=exec_cfg, force_normalized=is_admin)

    now = _utc_now()
    exp_utc = _as_utc(task.expires_at)
    if exp_utc is not None and now >= exp_utc:
        await settle_gateway_task_once(db, task, "expired", {}, error_msg="异步任务超过 TTL 已过期")
        return format_gateway_task_response(task, exec_cfg=exec_cfg, force_normalized=is_admin)

    last_polled_utc = _as_utc(task.last_polled_at)
    if (
        not force_upstream
        and last_polled_utc is not None
        and (now - last_polled_utc).total_seconds() < _CLIENT_POLL_THROTTLE_SEC
    ):
        return format_gateway_task_response(task, exec_cfg=exec_cfg, force_normalized=is_admin)

    provider = await db.get(Provider, task.provider_id) if task.provider_id is not None else None
    if provider is None:
        await settle_gateway_task_once(db, task, "failed", {}, error_msg="关联供应商已被删除")
        return format_gateway_task_response(task, exec_cfg=exec_cfg, force_normalized=is_admin)

    adapter = provider_registry.get(provider.adapter_type)
    snap = _safe_json_loads(task.request_snapshot_json, {})
    req_body = snap.get("request") if isinstance(snap, dict) and isinstance(snap.get("request"), dict) else {}

    upstream_json: dict[str, Any] | None = None
    if adapter.is_mock_mode(provider):
        resolution = str(req_body.get("resolution") or req_body.get("size") or "720p").strip().lower() or "720p"
        try:
            duration_sec = float(req_body.get("duration") or 5.0)
        except (TypeError, ValueError):
            duration_sec = 5.0
        est_video_tokens = max(1000, int(duration_sec * (50000 if "1080" in resolution else 25000)))
        upstream_json = {
            "task_id": task.upstream_task_id,
            "id": task.upstream_task_id,
            "object": "video.generation",
            "status": "succeeded",
            "progress": 100,
            "model": str(snap.get("_upstream_model") or task.logical_model),
            "video_meta": {"resolution": resolution, "duration": duration_sec},
            "usage": {"video_tokens": est_video_tokens, "total_tokens": est_video_tokens},
            "data": [{"url": f"https://mock.omnigate.local/videos/{task.task_id}.mp4"}],
        }
    else:
        poll_url = (task.upstream_poll_url or "").strip()
        if not poll_url:
            return format_gateway_task_response(task, exec_cfg=exec_cfg, force_normalized=is_admin)
        await validate_upstream_base_url_async(poll_url, provider.adapter_type)
        key_rec = await db.get(ProviderApiKey, task.provider_key_id) if task.provider_key_id is not None else None
        api_key_secret = decrypt_secret(key_rec.api_key) if key_rec is not None else ""
        poll_headers_extra = _safe_json_loads(task.upstream_poll_headers_json, {})
        headers = _merge_stage_headers(adapter.build_headers(provider, api_key_secret), poll_headers_extra)
        poll_method = (task.upstream_poll_method or "GET").strip().upper()
        poll_body = _safe_json_loads(task.upstream_poll_body_json, None) if task.upstream_poll_body_json else None

        try:
            req_kwargs: dict[str, Any] = {
                "headers": headers,
                "timeout": httpx.Timeout(max(5, int(provider.timeout_sec or 30))),
                "follow_redirects": False,
            }
            if poll_body is not None and poll_method in {"POST", "PUT", "DELETE"}:
                req_kwargs["json"] = poll_body
            resp = await get_http_client().request(poll_method, poll_url, **req_kwargs)
            if resp.status_code >= 500 or resp.status_code == 429:
                await _update_nonterminal_task_poll(
                    db,
                    task,
                    poll_attempts=func.coalesce(GatewayTask.poll_attempts, 0) + 1,
                    last_polled_at=now,
                    next_poll_at=now + timedelta(seconds=_ACTIVE_CLIENT_RECONCILE_DEFER_SEC),
                    updated_at=now,
                )
                return format_gateway_task_response(task, exec_cfg=exec_cfg, force_normalized=is_admin)
            if resp.status_code >= 400:
                err_txt = resp.text[:300]
                try:
                    err_obj = resp.json()
                    if isinstance(err_obj, dict):
                        ext_err = extract_async_fields(err_obj, exec_cfg, request_json=req_body)
                        err_txt = ext_err.get("error_message") or err_txt
                except ValueError:
                    err_obj = {"error": {"message": err_txt}}
                await settle_gateway_task_once(
                    db,
                    task,
                    "failed",
                    err_obj if isinstance(err_obj, dict) else {},
                    error_msg=f"上游轮询返回 HTTP {resp.status_code}: {err_txt}",
                    increment_poll=True,
                )
                return format_gateway_task_response(task, exec_cfg=exec_cfg, force_normalized=is_admin)
            parsed = resp.json()
            upstream_json = parsed if isinstance(parsed, dict) else {"raw": parsed}
        except (httpx.HTTPError, ValueError) as exc:
            await _update_nonterminal_task_poll(
                db,
                task,
                poll_attempts=func.coalesce(GatewayTask.poll_attempts, 0) + 1,
                last_polled_at=now,
                next_poll_at=now + timedelta(seconds=_ACTIVE_CLIENT_RECONCILE_DEFER_SEC),
                updated_at=now,
            )
            logger.warning("[OmniGate AsyncTask] Transient poll error for %s: %s", task_id, exc)
            return format_gateway_task_response(task, exec_cfg=exec_cfg, force_normalized=is_admin)

    extracted = extract_async_fields(upstream_json, exec_cfg, request_json=req_body)
    canonical_status = extracted.get("status") or "running"

    if canonical_status in TERMINAL_TASK_STATUSES:
        await settle_gateway_task_once(
            db,
            task,
            canonical_status,
            upstream_json,
            error_msg=extracted.get("error_message") or "",
            increment_poll=True,
        )
    else:
        await _update_nonterminal_task_poll(
            db,
            task,
            poll_attempts=func.coalesce(GatewayTask.poll_attempts, 0) + 1,
            last_polled_at=now,
            upstream_status=(extracted.get("raw_status") or canonical_status)[:64],
            progress=int(extracted.get("progress") or task.progress or 0),
            result_payload_json=json.dumps(upstream_json, ensure_ascii=False),
            status=canonical_status,
            next_poll_at=now + timedelta(seconds=_ACTIVE_CLIENT_RECONCILE_DEFER_SEC),
            updated_at=now,
        )

    return format_gateway_task_response(task, exec_cfg=exec_cfg, force_normalized=is_admin)


async def cancel_gateway_task(
    db: AsyncSession,
    task_id: str,
    *,
    app_key_id: int | None = None,
    is_admin: bool = False,
    reason: str = "canceled by caller",
) -> dict[str, Any]:
    """
    Cancel a non-terminal GatewayTask, best-effort notify upstream cancel URL,
    and atomically refund `reserved_cny` via `settle_gateway_task_once`.
    """
    stmt = select(GatewayTask).where(GatewayTask.task_id == task_id)
    if not is_admin:
        if app_key_id is None:
            raise HTTPException(status_code=401, detail="缺少有效的应用 App Key")
        stmt = stmt.where(GatewayTask.app_key_id == app_key_id)
    task = (await db.execute(stmt)).scalar_one_or_none()
    if task is None:
        raise HTTPException(status_code=404, detail="异步任务不存在或无权访问")

    exec_cfg = _extract_exec_cfg_from_task(task)
    if task.status in TERMINAL_TASK_STATUSES:
        return format_gateway_task_response(task, exec_cfg=exec_cfg, force_normalized=is_admin)

    cancel_url = (task.upstream_cancel_url or "").strip()
    if cancel_url and task.provider_id is not None:
        provider = await db.get(Provider, task.provider_id)
        if provider is not None and not provider_registry.get(provider.adapter_type).is_mock_mode(provider):
            try:
                await validate_upstream_base_url_async(cancel_url, provider.adapter_type)
                adapter = provider_registry.get(provider.adapter_type)
                key_rec = await db.get(ProviderApiKey, task.provider_key_id) if task.provider_key_id is not None else None
                secret = decrypt_secret(key_rec.api_key) if key_rec is not None else ""
                cancel_cfg = exec_cfg.get("cancel") if isinstance(exec_cfg.get("cancel"), dict) else {}
                headers = _merge_stage_headers(adapter.build_headers(provider, secret), cancel_cfg.get("headers"))
                cancel_method = (task.upstream_cancel_method or "POST").strip().upper()
                snap = _safe_json_loads(task.request_snapshot_json, {})
                cancel_body = render_body_template(
                    cancel_cfg.get("body_template"),
                    {"task_id": task.upstream_task_id, "model": snap.get("_upstream_model") or task.logical_model},
                )
                req_kwargs: dict[str, Any] = {
                    "headers": headers,
                    "timeout": httpx.Timeout(10.0),
                    "follow_redirects": False,
                }
                if cancel_body is not None and cancel_method in {"POST", "PUT", "DELETE"}:
                    req_kwargs["json"] = cancel_body
                await get_http_client().request(cancel_method, cancel_url, **req_kwargs)
            except Exception as exc:
                logger.warning("[OmniGate AsyncTask] Best-effort upstream cancel failed for %s: %s", task_id, exc)

    existing_res = _safe_json_loads(task.result_payload_json, {})
    await settle_gateway_task_once(
        db,
        task,
        "canceled",
        existing_res if isinstance(existing_res, dict) else {},
        error_msg=reason,
    )
    return format_gateway_task_response(task, exec_cfg=exec_cfg, force_normalized=is_admin)
