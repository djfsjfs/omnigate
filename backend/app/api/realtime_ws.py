from __future__ import annotations

import asyncio
import base64
from collections import deque
from dataclasses import dataclass, field
import json
import logging
import time
from typing import Any
import uuid

from fastapi import APIRouter, WebSocket, WebSocketDisconnect
from sqlalchemy import select, update

from app.config import settings
from app.core.fast_json import fast_dumps, fast_loads
from app.core.finops_reports import deduct_department_budget
from app.core.kernel import gateway_kernel
from app.core.log_storage import log_storage
from app.core.metrics import metrics_collector
from app.core.plugin_engine import PluginBlockError, PluginContext, plugin_manager
from app.core.pricing import calculate_model_cost
from app.core.providers import provider_registry
from app.core.security import extract_client_ip, mask_app_key, validate_upstream_base_url_async
from app.db.database import AsyncSessionLocal
from app.db.models import AuditLog, DepartmentBudget, EndUserQuota, ProviderModel, VirtualKey
from app.plugins import auth_quota_plugin
from app.plugins.end_user_quota import deduct_end_user_quota

logger = logging.getLogger("omnigate.realtime_ws")

realtime_router = APIRouter(tags=["realtime-ws"])
_DETACHED_WS_FINALIZE_TASKS = gateway_kernel._detached_tasks

_MOCK_AUDIO_CHUNK_B64 = base64.b64encode(b"\x00\x01" * 240).decode("ascii")  # 480 bytes (~10ms @ 24kHz PCM16)


def _extract_ws_api_key(websocket: WebSocket) -> tuple[str, str | None]:
    """
    Extract App Key from WebSocket handshake:
      1. `Authorization: Bearer <key>`
      2. Query parameter `?api_key=<key>`
      3. Browser OpenAI Realtime standard `Sec-WebSocket-Protocol: realtime, openai-insecure-api-key.<key>`
    Returns (api_key, chosen_subprotocol).
    """
    raw_proto = websocket.headers.get("sec-websocket-protocol") or ""
    protos = [p.strip() for p in raw_proto.split(",") if p.strip()]
    chosen_subproto = "realtime" if "realtime" in protos else None

    auth_hdr = websocket.headers.get("authorization") or ""
    if auth_hdr.strip():
        parts = auth_hdr.strip().split(" ", 1)
        if len(parts) == 2 and parts[0].lower() == "bearer":
            return parts[1].strip(), chosen_subproto
        return auth_hdr.strip(), chosen_subproto

    q_key = (websocket.query_params.get("api_key") or "").strip()
    if q_key:
        return q_key, chosen_subproto

    for p in protos:
        if p.startswith("openai-insecure-api-key."):
            return p[len("openai-insecure-api-key.") :].strip(), chosen_subproto

    return "", chosen_subproto


def _extract_ws_client_ip(websocket: WebSocket) -> str:
    # Reuse security.extract_client_ip (rightmost untrusted X-Forwarded-For hop + CIDR trusted proxy check)
    return extract_client_ip(websocket)


async def _recv_ws_or_stop(
    websocket: WebSocket,
    stop_event: asyncio.Event,
    timeout: float,
) -> tuple[str, dict[str, Any] | None]:
    """Wait for the next WS message OR immediate stop_event cutoff without hanging until idle_timeout_sec."""
    if stop_event.is_set():
        return "stopped", None
    recv_task = asyncio.create_task(websocket.receive())
    stop_task = asyncio.create_task(stop_event.wait())
    try:
        done, pending = await asyncio.wait(
            {recv_task, stop_task},
            timeout=max(0.05, timeout),
            return_when=asyncio.FIRST_COMPLETED,
        )
        for p in pending:
            p.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        if not done:
            return "timeout", None
        if stop_task in done and stop_event.is_set():
            return "stopped", None
        try:
            msg = recv_task.result()
            return "message", msg
        except WebSocketDisconnect:
            return "disconnect", None
    except asyncio.CancelledError:
        recv_task.cancel()
        stop_task.cancel()
        raise


def _block_error_to_ws_code(status_code: int) -> int:
    mapping = {
        401: 4401,
        402: 4002,
        403: 4403,
        404: 4404,
        429: 4029,
        503: 4503,
    }
    return mapping.get(status_code, 4400)


@dataclass
class _RealtimeSessionMeter:
    """Tracks cumulative and incremental (unbilled delta) usage for a live WebSocket session."""

    started_at: float = field(default_factory=time.monotonic)
    last_billed_at: float = field(default_factory=time.monotonic)
    last_activity_at: float = field(default_factory=time.monotonic)

    # Cumulative totals (for AuditLog)
    total_input_text_tokens: int = 0
    total_output_text_tokens: int = 0
    total_input_audio_tokens: int = 0
    total_output_audio_tokens: int = 0
    total_cached_tokens: int = 0
    total_audio_in_bytes: int = 0
    total_audio_out_bytes: int = 0
    total_messages_in: int = 0
    total_messages_out: int = 0
    turns_completed: int = 0
    total_cost_cny: float = 0.0
    total_base_cost_cny: float = 0.0
    settlement_count: int = 0
    last_billing_mode: str = "realtime_ws"
    last_plugin_name: str = "realtime_ws"
    last_matched_tier: str = ""
    last_formula_used: str = ""
    last_applied_discount: float = 1.0
    last_in_off_peak: bool = False

    # Pending unbilled deltas
    delta_input_text_tokens: int = 0
    delta_output_text_tokens: int = 0
    delta_input_audio_tokens: int = 0
    delta_output_audio_tokens: int = 0
    delta_cached_tokens: int = 0
    delta_cached_text_tokens: int = 0
    delta_cached_audio_tokens: int = 0
    delta_audio_in_bytes: int = 0
    delta_audio_out_bytes: int = 0

    # Flow control counters
    rate_limit_hits: int = 0
    cutoff_reason: str = ""
    _in_timestamps: deque[float] = field(default_factory=deque)

    def check_mps_allowed(self, max_mps: int, now: float) -> bool:
        if max_mps <= 0:
            return True
        cutoff = now - 1.0
        while self._in_timestamps and self._in_timestamps[0] < cutoff:
            self._in_timestamps.popleft()
        if len(self._in_timestamps) >= max_mps:
            self.rate_limit_hits += 1
            return False
        self._in_timestamps.append(now)
        return True

    def record_audio_in(self, audio_b64: str) -> None:
        if not audio_b64:
            return
        # Approximate decoded byte length without heavy decoding overhead
        raw_len = (len(audio_b64) * 3) // 4
        self.total_audio_in_bytes += raw_len
        self.delta_audio_in_bytes += raw_len

    def record_audio_out(self, audio_b64: str) -> None:
        if not audio_b64:
            return
        raw_len = (len(audio_b64) * 3) // 4
        self.total_audio_out_bytes += raw_len
        self.delta_audio_out_bytes += raw_len

    def record_usage_event(self, usage: dict[str, Any]) -> None:
        """Ingest OpenAI Realtime `response.done` usage object into pending deltas & totals."""
        if not isinstance(usage, dict):
            return
        in_details = usage.get("input_token_details") or {}
        out_details = usage.get("output_token_details") or {}
        cached_details = in_details.get("cached_tokens_details") or {}

        in_text = int(in_details.get("text_tokens") or 0)
        in_audio = int(in_details.get("audio_tokens") or 0)
        cached = int(in_details.get("cached_tokens") or 0)
        cached_text = int(cached_details.get("text_tokens") or 0) if isinstance(cached_details, dict) else 0
        cached_audio = int(cached_details.get("audio_tokens") or 0) if isinstance(cached_details, dict) else 0
        if cached == 0 and (cached_text > 0 or cached_audio > 0):
            cached = cached_text + cached_audio
        out_text = int(out_details.get("text_tokens") or 0)
        out_audio = int(out_details.get("audio_tokens") or 0)

        # Fallback if provider only reports aggregate input_tokens / output_tokens
        if in_text == 0 and in_audio == 0:
            in_text = int(usage.get("input_tokens") or usage.get("prompt_tokens") or 0)
        if out_text == 0 and out_audio == 0:
            out_text = int(usage.get("output_tokens") or usage.get("completion_tokens") or 0)

        self.total_input_text_tokens += max(0, in_text)
        self.total_input_audio_tokens += max(0, in_audio)
        self.total_cached_tokens += max(0, cached)
        self.total_output_text_tokens += max(0, out_text)
        self.total_output_audio_tokens += max(0, out_audio)

        self.delta_input_text_tokens += max(0, in_text)
        self.delta_input_audio_tokens += max(0, in_audio)
        self.delta_cached_tokens += max(0, cached)
        self.delta_cached_text_tokens += max(0, cached_text)
        self.delta_cached_audio_tokens += max(0, cached_audio)
        self.delta_output_text_tokens += max(0, out_text)
        self.delta_output_audio_tokens += max(0, out_audio)
        self.turns_completed += 1

    def pop_delta_snapshot(self, now: float) -> tuple[int, int, int, dict[str, Any]]:
        """Atomically extract unbilled delta metrics and advance last_billed_at."""
        dur_sec = max(0.0, now - self.last_billed_at)
        self.last_billed_at = now

        p_tok = self.delta_input_text_tokens + self.delta_input_audio_tokens
        c_tok = self.delta_output_text_tokens + self.delta_output_audio_tokens
        cached = self.delta_cached_tokens

        ws_delta = {
            "input_text_tokens": self.delta_input_text_tokens,
            "output_text_tokens": self.delta_output_text_tokens,
            "input_audio_tokens": self.delta_input_audio_tokens,
            "output_audio_tokens": self.delta_output_audio_tokens,
            "cached_tokens": self.delta_cached_tokens,
            "cached_text_tokens": self.delta_cached_text_tokens,
            "cached_audio_tokens": self.delta_cached_audio_tokens,
            "duration_sec": round(dur_sec, 4),
            "audio_in_sec": round(self.delta_audio_in_bytes / 48000.0, 4),
            "audio_out_sec": round(self.delta_audio_out_bytes / 48000.0, 4),
            "messages_in": self.total_messages_in,
            "messages_out": self.total_messages_out,
        }

        self.delta_input_text_tokens = 0
        self.delta_output_text_tokens = 0
        self.delta_input_audio_tokens = 0
        self.delta_output_audio_tokens = 0
        self.delta_cached_tokens = 0
        self.delta_cached_text_tokens = 0
        self.delta_cached_audio_tokens = 0
        self.delta_audio_in_bytes = 0
        self.delta_audio_out_bytes = 0
        return p_tok, c_tok, cached, ws_delta


async def _safe_ws_send_json(websocket: WebSocket, payload: dict[str, Any], timeout: float = 15.0) -> bool:
    try:
        await asyncio.wait_for(websocket.send_text(fast_dumps(payload)), timeout=timeout)
        return True
    except Exception:
        return False


async def _settle_incremental_cost(
    *,
    pm_snapshot: ProviderModel,
    key_id: int | None,
    key_budget_cny: float,
    key_department: str,
    caller_user: str,
    meter: _RealtimeSessionMeter,
    settle_lock: asyncio.Lock,
    check_budget: bool = True,
) -> tuple[float, bool]:
    """
    Compute delta cost via calculate_model_cost(), atomically deduct from DB,
    and return (delta_cost_cny, budget_exhausted).
    """
    async with settle_lock:
        now = time.monotonic()
        p_tok, c_tok, cached, ws_delta = meter.pop_delta_snapshot(now)
        has_usage = (
            p_tok > 0
            or c_tok > 0
            or ws_delta["audio_in_sec"] > 0
            or ws_delta["audio_out_sec"] > 0
            or ws_delta["duration_sec"] > 0.01
        )
        if not has_usage:
            return 0.0, False

        breakdown = calculate_model_cost(
            pm=pm_snapshot,
            prompt_tokens=p_tok,
            completion_tokens=c_tok,
            cached_tokens=cached,
            ws_data=ws_delta,
            billing_metrics=ws_delta,
        )
        delta_cost = float(breakdown.cost_cny or 0.0)
        meter.total_cost_cny = round(meter.total_cost_cny + delta_cost, 6)
        meter.total_base_cost_cny = round(meter.total_base_cost_cny + float(breakdown.base_cost_cny or delta_cost), 6)
        meter.settlement_count += 1
        meter.last_billing_mode = breakdown.billing_mode or "realtime_ws"
        meter.last_plugin_name = breakdown.plugin_name or "realtime_ws"
        meter.last_matched_tier = breakdown.matched_tier or ""
        meter.last_formula_used = breakdown.formula_used or ""
        meter.last_applied_discount = breakdown.applied_discount
        meter.last_in_off_peak = bool(breakdown.in_off_peak)

        budget_exhausted = False
        if key_id is not None and (delta_cost > 0 or check_budget):
            async with AsyncSessionLocal() as db:
                if delta_cost > 0:
                    await db.execute(
                        update(VirtualKey)
                        .where(VirtualKey.id == key_id)
                        .values(used_cny=VirtualKey.used_cny + delta_cost)
                        .execution_options(synchronize_session=False)
                    )
                    await deduct_department_budget(db, key_department, delta_cost)
                    await deduct_end_user_quota(db, caller_user, delta_cost)
                    await db.commit()
                if check_budget and key_budget_cny > 0:
                    # B-08: Include VirtualKey.reserved_cny so concurrent async tasks cannot cause budget overrun
                    vk_row = (
                        await db.execute(
                            select(VirtualKey.used_cny, VirtualKey.reserved_cny).where(VirtualKey.id == key_id)
                        )
                    ).first()
                    if vk_row is not None:
                        effective_used = float(vk_row[0] or 0.0) + float(vk_row[1] or 0.0)
                        if effective_used >= key_budget_cny:
                            budget_exhausted = True
                if check_budget and not budget_exhausted and key_department:
                    dept_row = (
                        await db.execute(
                            select(DepartmentBudget.used_cny, DepartmentBudget.budget_cny).where(
                                DepartmentBudget.department == key_department,
                                DepartmentBudget.enabled.is_(True),
                            )
                        )
                    ).first()
                    if dept_row is not None and float(dept_row[1] or 0.0) > 0.0:
                        if float(dept_row[0] or 0.0) >= float(dept_row[1] or 0.0):
                            budget_exhausted = True
                if check_budget and not budget_exhausted and caller_user:
                    eu_row = (
                        await db.execute(
                            select(
                                EndUserQuota.used_daily_cny,
                                EndUserQuota.daily_budget_cny,
                                EndUserQuota.used_monthly_cny,
                                EndUserQuota.monthly_budget_cny,
                            ).where(
                                EndUserQuota.user_id == caller_user,
                                EndUserQuota.enabled.is_(True),
                            )
                        )
                    ).first()
                    if eu_row is not None:
                        d_cap = float(eu_row[1] or 0.0)
                        m_cap = float(eu_row[3] or 0.0)
                        if (d_cap > 0.0 and float(eu_row[0] or 0.0) >= d_cap) or (
                            m_cap > 0.0 and float(eu_row[2] or 0.0) >= m_cap
                        ):
                            budget_exhausted = True
        return delta_cost, budget_exhausted


async def _write_realtime_audit_log(
    *,
    ctx: PluginContext,
    key_masked: str,
    key_department: str,
    provider_name: str,
    key_label: str,
    meter: _RealtimeSessionMeter,
    status_code: int,
) -> None:
    total_ms = max(1, int((time.monotonic() - meter.started_at) * 1000))
    total_p = meter.total_input_text_tokens + meter.total_input_audio_tokens
    total_c = meter.total_output_text_tokens + meter.total_output_audio_tokens

    trace_snapshot = [t.to_dict() for t in ctx.plugin_trace]
    trace_snapshot.append(
        {
            "plugin": "realtime_ws",
            "priority": 90,
            "phase": "post",
            "status": "warn" if meter.cutoff_reason else "ok",
            "detail": (
                f"Realtime WS 结算：{meter.turns_completed} 轮 · "
                f"文本({meter.total_input_text_tokens}/{meter.total_output_text_tokens}) · "
                f"音频({meter.total_input_audio_tokens}/{meter.total_output_audio_tokens}) · "
                f"时长 {total_ms / 1000.0:.2f}s · 增量扣费 {meter.settlement_count} 次 · "
                f"合计 ¥{meter.total_cost_cny:.6f}"
                + (f" · 触发控制:{meter.cutoff_reason}" if meter.cutoff_reason else "")
            ),
            "duration_ms": float(total_ms),
        }
    )

    ws_billing_breakdown = {
        "source": "recorded",
        "billing_mode": meter.last_billing_mode or "realtime_ws",
        "plugin_name": meter.last_plugin_name or "realtime_ws",
        "matched_tier": meter.last_matched_tier or "",
        "formula_used": (meter.last_formula_used or "realtime_ws_dual_track")[:240],
        "extracted_metrics": {
            "input_text_tokens": meter.total_input_text_tokens,
            "output_text_tokens": meter.total_output_text_tokens,
            "input_audio_tokens": meter.total_input_audio_tokens,
            "output_audio_tokens": meter.total_output_audio_tokens,
            "cached_tokens": meter.total_cached_tokens,
            "duration_sec": round(total_ms / 1000.0, 2),
            "turns_completed": meter.turns_completed,
            "settlement_count": meter.settlement_count,
        },
        "extracted_sources": {},
        "base_cost_cny": round(meter.total_base_cost_cny, 6),
        "applied_discount": meter.last_applied_discount,
        "in_off_peak": meter.last_in_off_peak,
        "cutoff_reason": meter.cutoff_reason or "",
        "cost_cny": round(meter.total_cost_cny, 6),
        "summary": (
            f"Realtime WS · {meter.turns_completed} 轮 · "
            f"文本({meter.total_input_text_tokens}/{meter.total_output_text_tokens}) · "
            f"音频({meter.total_input_audio_tokens}/{meter.total_output_audio_tokens}) · "
            f"¥{meter.total_cost_cny:.6f}"
        ),
    }

    artifacts = await log_storage.write_audit_artifacts(
        request_id=ctx.request_id,
        plugin_trace=trace_snapshot,
        replay_payload_json="",
        full_response_payload=None,
        billing_breakdown=ws_billing_breakdown,
        meta={
            "logical_model": (ctx.logical_model or "")[:120],
            "provider_name": (provider_name or "")[:100],
            "status_code": status_code,
            "tags": list(ctx.tags),
            "department": key_department,
            "caller_user": (ctx.caller_user or "")[:120],
            "prompt_preview": f"[Realtime WS] {meter.total_messages_in} in / {meter.total_messages_out} out",
            "blocked_code": meter.cutoff_reason or ctx.blocked_code,
            "blocked_message": ctx.blocked_message,
        },
    )

    async with AsyncSessionLocal() as db:
        log = AuditLog(
            request_id=ctx.request_id,
            key_value=key_masked,
            logical_model=(ctx.logical_model or "")[:120],
            provider_name=(provider_name or "")[:100],
            provider_key_label=(key_label or "")[:80],
            status_code=status_code,
            tags=",".join(ctx.tags)[:255],
            ttft_ms=min(total_ms, 50),
            total_ms=total_ms,
            prompt_tokens=total_p,
            completion_tokens=total_c,
            cached_tokens=meter.total_cached_tokens,
            cache_write_tokens=0,
            free_tokens_consumed=0,
            cost_cny=meter.total_cost_cny,
            department=key_department,
            caller_user=(ctx.caller_user or "")[:120],
            caller_trace_id=(ctx.caller_trace_id or "")[:120],
            cost_tags=(ctx.cost_tags or "")[:255],
            prompt_preview=f"[Realtime WS] {meter.total_messages_in} in / {meter.total_messages_out} out",
            request_payload_json=artifacts.inline_payload_json,
            plugin_trace_json=artifacts.inline_trace_json,
            payload_uri=artifacts.payload_uri,
            trace_ref=artifacts.trace_ref,
        )
        db.add(log)
        await db.commit()

    metrics_collector.record_request(
        model=ctx.logical_model,
        provider=provider_name,
        status_code=status_code,
        ttft_ms=min(total_ms, 50),
        prompt_tokens=total_p,
        completion_tokens=total_c,
        cost_cny=meter.total_cost_cny,
        cache_hit=False,
        fallback_triggered=False,
        blocked=bool(meter.cutoff_reason) or status_code in {401, 402, 403, 429},
        department=key_department,
    )


async def _handle_mock_realtime_event(
    websocket: WebSocket,
    event: dict[str, Any],
    model_name: str,
    meter: _RealtimeSessionMeter,
    pending_text_buf: list[str],
    pending_audio_bytes: list[int],
    on_response_done,
) -> bool:
    """In-process OpenAI Realtime compatible mock server for zero-dependency demos & CI tests."""
    etype = str(event.get("type") or "").strip()
    if etype == "session.update":
        ok = await _safe_ws_send_json(
            websocket,
            {"type": "session.updated", "session": {"model": model_name, **(event.get("session") or {})}},
        )
        if ok:
            meter.total_messages_out += 1
        return ok

    if etype == "input_audio_buffer.append":
        audio_b64 = str(event.get("audio") or "")
        meter.record_audio_in(audio_b64)
        pending_audio_bytes[0] += (len(audio_b64) * 3) // 4
        return True

    if etype == "input_audio_buffer.commit":
        ok = await _safe_ws_send_json(
            websocket,
            {"type": "input_audio_buffer.committed", "item_id": f"item_{uuid.uuid4().hex[:10]}"},
        )
        if ok:
            meter.total_messages_out += 1
        return ok

    if etype == "conversation.item.create":
        item = event.get("item") or {}
        content = item.get("content") or []
        if isinstance(content, list):
            for part in content:
                if isinstance(part, dict) and part.get("text"):
                    pending_text_buf.append(str(part["text"]))
        ok = await _safe_ws_send_json(
            websocket,
            {"type": "conversation.item.created", "item": item},
        )
        if ok:
            meter.total_messages_out += 1
        return ok

    if etype == "response.create":
        resp_id = f"resp_{uuid.uuid4().hex[:12]}"
        req_resp = event.get("response") or {}
        instructions = str(req_resp.get("instructions") or "")
        user_text = " ".join(pending_text_buf).strip() or instructions or "Realtime 语音交互"
        pending_text_buf.clear()
        in_audio_bytes = pending_audio_bytes[0]
        pending_audio_bytes[0] = 0

        reply_text = f"【OmniGate Mock Realtime】已收到：{user_text[:80]}"
        in_text_tok = max(12, len(user_text) * 2)
        out_text_tok = max(16, len(reply_text) * 2)
        in_audio_tok = max(0, int(in_audio_bytes / 16))
        out_audio_tok = max(64, int(len(reply_text) * 4))

        # Allow test/client override of simulated token volume in mock mode
        mock_usage_override = event.get("mock_usage")
        if isinstance(mock_usage_override, dict):
            usage = mock_usage_override
        else:
            usage = {
                "total_tokens": in_text_tok + in_audio_tok + out_text_tok + out_audio_tok,
                "input_tokens": in_text_tok + in_audio_tok,
                "output_tokens": out_text_tok + out_audio_tok,
                "input_token_details": {
                    "text_tokens": in_text_tok,
                    "audio_tokens": in_audio_tok,
                    "cached_tokens": 0,
                },
                "output_token_details": {
                    "text_tokens": out_text_tok,
                    "audio_tokens": out_audio_tok,
                },
            }

        frames = [
            {"type": "response.created", "response": {"id": resp_id, "status": "in_progress", "model": model_name}},
            {"type": "response.text.delta", "response_id": resp_id, "delta": reply_text},
            {"type": "response.audio.delta", "response_id": resp_id, "delta": _MOCK_AUDIO_CHUNK_B64},
            {
                "type": "response.done",
                "response": {
                    "id": resp_id,
                    "status": "completed",
                    "model": model_name,
                    "output_text": reply_text,
                    "usage": usage,
                },
            },
        ]
        meter.record_audio_out(_MOCK_AUDIO_CHUNK_B64)
        meter.record_usage_event(usage)
        for frame in frames[:-1]:
            if not await _safe_ws_send_json(websocket, frame):
                return False
            meter.total_messages_out += 1
        # Commit incremental billing BEFORE sending response.done so DB state is immediately consistent
        exhausted = await on_response_done(defer_cutoff=True)
        if not await _safe_ws_send_json(websocket, frames[-1]):
            return False
        meter.total_messages_out += 1
        if exhausted:
            await on_response_done(trigger_only=True)
            return False
        return True

    # Unknown ping/event: echo minimal ack
    ok = await _safe_ws_send_json(websocket, {"type": "omnigate.ack", "received_type": etype or "unknown"})
    if ok:
        meter.total_messages_out += 1
    return ok


@realtime_router.websocket("/v1/realtime")
async def realtime_websocket_proxy(websocket: WebSocket) -> None:
    """
    OpenAI Realtime API 兼容全双工 WebSocket 代理：
    - 握手鉴权（Authorization / ?api_key / Sec-WebSocket-Protocol）+ 全套前置治理插件（并发槽位/区域/预算/路由）
    - 4 层流控：应用并发槽位 + 单连接 MPS/帧字节上限 + 空闲超时与背压 + 最大会话时长与实时预算熔断
    - 增量计费：每次 response.done 与周期心跳实时按模型计费规则扣减预算，超预算即时发 error 并 4002 断开
    - 异常安全兜底：finally 强制结算尾差、写入 AuditLog、释放并发槽位
    """
    api_key, chosen_subproto = _extract_ws_api_key(websocket)
    model_name = (websocket.query_params.get("model") or "chat-fast").strip()
    client_ip = _extract_ws_client_ip(websocket)
    caller_user = (websocket.headers.get("x-omnigate-user") or "").strip()[:120]
    caller_trace_id = (websocket.headers.get("x-omnigate-trace-id") or "").strip()[:120]
    cost_tags = (websocket.headers.get("x-omnigate-tags") or "").strip()[:255]

    ctx = PluginContext(
        api_key=api_key,
        logical_model=model_name,
        messages=[{"role": "user", "content": f"[realtime-ws:{model_name}]"}],
        extra_params={"_skip_response_cache": True, "_skip_quality_eval": True, "_skip_downgrade": True},
        client_ip=client_ip,
        caller_user=caller_user,
        caller_trace_id=caller_trace_id,
        cost_tags=cost_tags,
    )
    ctx.add_tag("realtime_ws")

    # 1. Pre-connect governance gate (short-lived DB session — released before WS loop starts!)
    try:
        async with AsyncSessionLocal() as db:
            ctx.db = db
            await plugin_manager.run_before_request(ctx)
            cand = ctx.selected_candidate or (ctx.route_candidates[0] if ctx.route_candidates else None)
            if cand is None:
                raise PluginBlockError(503, "no_route_candidate", f"模型 {model_name} 无可用路由候选", "smart_router")
            # Snapshot ORM attributes needed during the long-lived WS session so no DB session is held open
            key_id = ctx.key_record.id if ctx.key_record is not None else None
            key_budget_cny = float(ctx.key_record.budget_cny or 0.0) if ctx.key_record is not None else 0.0
            key_masked = (
                (getattr(ctx.key_record, "key_masked", "") or "") if ctx.key_record is not None else ""
            ) or mask_app_key(api_key)
            key_department = (getattr(ctx.key_record, "department", "") if ctx.key_record is not None else "") or "默认部门"
            provider_obj = cand.provider
            pm_snapshot = cand.provider_model
            api_key_secret = cand.api_key_secret
            key_label = cand.key_label
            provider_name = provider_obj.name
            adapter = provider_registry.get(provider_obj.adapter_type)
            is_mock = adapter.is_mock_mode(provider_obj)
            upstream_ws_url = (
                ""
                if is_mock
                else adapter.resolve_endpoint(
                    provider_obj,
                    "realtime_ws",
                    pm_snapshot.upstream_model,
                    model_override=getattr(pm_snapshot, "upstream_endpoint_override", "") or "",
                )
            )
            upstream_headers = {} if is_mock else adapter.build_headers(provider_obj, api_key_secret)
            if not is_mock:
                await validate_upstream_base_url_async(
                    upstream_ws_url,
                    provider_obj.adapter_type,
                    allow_ws=True,
                )
    except PluginBlockError as exc:
        ctx.status_code = exc.status_code
        ctx.blocked_code = exc.error_code
        ctx.blocked_message = exc.message
        try:
            async with AsyncSessionLocal() as db:
                ctx.db = db
                await plugin_manager.run_on_error(ctx, exc)
                await plugin_manager.run_after_response(ctx)
        finally:
            auth_quota_plugin.release_for_ctx(ctx)
        await websocket.accept(subprotocol=chosen_subproto)
        await _safe_ws_send_json(
            websocket,
            {
                "type": "error",
                "error": {
                    "code": exc.error_code,
                    "message": exc.message,
                    "status": exc.status_code,
                    "request_id": ctx.request_id,
                },
            },
        )
        await websocket.close(code=_block_error_to_ws_code(exc.status_code), reason=exc.error_code[:100])
        return
    except Exception as exc:
        auth_quota_plugin.release_for_ctx(ctx)
        await websocket.accept(subprotocol=chosen_subproto)
        await _safe_ws_send_json(
            websocket,
            {"type": "error", "error": {"code": "realtime_init_error", "message": str(exc)[:240]}},
        )
        await websocket.close(code=4500, reason="realtime_init_error")
        return

    # 2. Accept client WebSocket handshake
    await websocket.accept(subprotocol=chosen_subproto)

    max_mps = max(1, int(settings.omnigate_ws_max_mps))
    max_frame_bytes = max(1024, int(settings.omnigate_ws_max_frame_bytes))
    idle_timeout_sec = max(1.0, float(settings.omnigate_ws_idle_timeout_sec))
    max_session_sec = max(2.0, float(settings.omnigate_ws_max_session_sec))
    meter_interval_sec = max(0.5, float(settings.omnigate_ws_meter_interval_sec))

    # Determine whether budget check is active on auth_quota plugin
    auth_cfg = plugin_manager.get_global_config("auth_quota") or {}
    check_budget = bool((auth_cfg.get("config") or {}).get("check_budget", True))

    meter = _RealtimeSessionMeter()
    settle_lock = asyncio.Lock()
    stop_event = asyncio.Event()
    final_status_code = 200
    close_code = 1000
    close_reason = "normal_closure"

    async def _trigger_cutoff(reason: str, message: str, ws_close_code: int, http_status: int) -> None:
        nonlocal final_status_code, close_code, close_reason
        if stop_event.is_set():
            return
        meter.cutoff_reason = reason
        final_status_code = http_status
        close_code = ws_close_code
        close_reason = reason
        ctx.add_tag(f"ws_cutoff:{reason}")
        await _safe_ws_send_json(
            websocket,
            {
                "type": "error",
                "error": {"code": reason, "message": message, "request_id": ctx.request_id},
            },
        )
        stop_event.set()

    async def _settle_and_enforce(*, defer_cutoff: bool = False, trigger_only: bool = False) -> bool:
        if trigger_only:
            await _trigger_cutoff(
                "budget_exceeded",
                "实时会话期间应用预算已耗尽，连接已由网关流控强制熔断",
                4002,
                402,
            )
            return True
        _delta_cost, exhausted = await _settle_incremental_cost(
            pm_snapshot=pm_snapshot,
            key_id=key_id,
            key_budget_cny=key_budget_cny,
            key_department=key_department,
            caller_user=caller_user,
            meter=meter,
            settle_lock=settle_lock,
            check_budget=check_budget,
        )
        if exhausted and not defer_cutoff:
            await _trigger_cutoff(
                "budget_exceeded",
                "实时会话期间应用预算已耗尽，连接已由网关流控强制熔断",
                4002,
                402,
            )
            return True
        return exhausted

    async def _periodic_meter_loop() -> None:
        try:
            while not stop_event.is_set():
                await asyncio.sleep(min(meter_interval_sec, max(0.2, max_session_sec / 4.0)))
                if stop_event.is_set():
                    break
                elapsed = time.monotonic() - meter.started_at
                if elapsed >= max_session_sec:
                    await _trigger_cutoff(
                        "session_timeout",
                        f"实时会话已达到最大时长上限（{int(max_session_sec)} 秒），连接自动关闭",
                        4008,
                        408,
                    )
                    break
                if await _settle_and_enforce():
                    break
        except asyncio.CancelledError:
            pass

    meter_task = asyncio.create_task(_periodic_meter_loop())
    upstream_task: asyncio.Task[Any] | None = None
    upstream_ws: Any = None

    try:
        if is_mock:
            await _safe_ws_send_json(
                websocket,
                {
                    "type": "session.created",
                    "session": {
                        "id": f"sess_{ctx.request_id}",
                        "model": model_name,
                        "provider": provider_name,
                        "flow_control": {
                            "max_mps": max_mps,
                            "max_frame_bytes": max_frame_bytes,
                            "idle_timeout_sec": idle_timeout_sec,
                            "max_session_sec": max_session_sec,
                        },
                    },
                },
            )
            meter.total_messages_out += 1
            pending_text_buf: list[str] = []
            pending_audio_bytes = [0]

            while not stop_event.is_set():
                remaining_session = max_session_sec - (time.monotonic() - meter.started_at)
                if remaining_session <= 0:
                    await _trigger_cutoff(
                        "session_timeout",
                        f"实时会话已达到最大时长上限（{int(max_session_sec)} 秒）",
                        4008,
                        408,
                    )
                    break
                recv_timeout = min(idle_timeout_sec, max(0.1, remaining_session))
                ev_kind, msg = await _recv_ws_or_stop(websocket, stop_event, recv_timeout)
                if ev_kind in {"stopped", "disconnect"}:
                    break
                if ev_kind == "timeout":
                    if time.monotonic() - meter.started_at >= max_session_sec:
                        await _trigger_cutoff("session_timeout", "实时会话超时断开", 4008, 408)
                    else:
                        await _trigger_cutoff(
                            "idle_timeout",
                            f"超过 {int(idle_timeout_sec)} 秒无消息交互，空闲连接已回收",
                            4008,
                            408,
                        )
                    break
                if not msg or msg.get("type") == "websocket.disconnect":
                    break

                raw_text = msg.get("text")
                raw_bytes = msg.get("bytes")
                frame_size = len(raw_text.encode("utf-8")) if raw_text is not None else len(raw_bytes or b"")
                now_ts = time.monotonic()
                meter.last_activity_at = now_ts

                # Tier 2 Flow Control: Frame byte limit
                if frame_size > max_frame_bytes:
                    await _trigger_cutoff(
                        "frame_too_large",
                        f"单帧消息体积 ({frame_size} B) 超过网关限制 ({max_frame_bytes} B)",
                        1009,
                        413,
                    )
                    break

                # Tier 2 Flow Control: Sliding-window MPS rate limit
                if not meter.check_mps_allowed(max_mps, now_ts):
                    await _safe_ws_send_json(
                        websocket,
                        {
                            "type": "error",
                            "error": {
                                "code": "rate_limit_exceeded",
                                "message": f"WebSocket 消息发送速率超限（上限 {max_mps} msg/s）",
                            },
                        },
                    )
                    if meter.rate_limit_hits >= 5:
                        await _trigger_cutoff("rate_limit_exceeded", "持续超出 WS 速率限制，连接已断开", 4029, 429)
                        break
                    continue

                meter.total_messages_in += 1
                if raw_bytes is not None:
                    meter.total_audio_in_bytes += len(raw_bytes)
                    meter.delta_audio_in_bytes += len(raw_bytes)
                    pending_audio_bytes[0] += len(raw_bytes)
                    continue

                try:
                    event = fast_loads(raw_text or "{}")
                except json.JSONDecodeError:
                    await _safe_ws_send_json(
                        websocket,
                        {"type": "error", "error": {"code": "invalid_json", "message": "消息体必须为合法 JSON"}},
                    )
                    continue

                if not isinstance(event, dict):
                    continue
                ok = await _handle_mock_realtime_event(
                    websocket=websocket,
                    event=event,
                    model_name=model_name,
                    meter=meter,
                    pending_text_buf=pending_text_buf,
                    pending_audio_bytes=pending_audio_bytes,
                    on_response_done=_settle_and_enforce,
                )
                if not ok:
                    break
        else:
            # Real upstream full-duplex WebSocket proxy (OpenAI Realtime / Azure / compatible)
            import websockets

            extra_hdrs = {
                k: v
                for k, v in upstream_headers.items()
                if k.lower() not in {"content-type", "host", "connection", "upgrade"}
            }
            extra_hdrs.setdefault("OpenAI-Beta", "realtime=v1")
            upstream_ws = await asyncio.wait_for(
                websockets.connect(
                    upstream_ws_url,
                    additional_headers=extra_hdrs,
                    max_size=max_frame_bytes * 4,
                    ping_interval=20,
                    ping_timeout=20,
                ),
                timeout=float(provider_obj.timeout_sec or 30),
            )

            async def _upstream_to_client() -> None:
                try:
                    async for raw_msg in upstream_ws:
                        if stop_event.is_set():
                            break
                        meter.last_activity_at = time.monotonic()
                        if isinstance(raw_msg, bytes):
                            meter.total_audio_out_bytes += len(raw_msg)
                            meter.delta_audio_out_bytes += len(raw_msg)
                            await asyncio.wait_for(websocket.send_bytes(raw_msg), timeout=15.0)
                            meter.total_messages_out += 1
                            continue
                        try:
                            parsed = fast_loads(raw_msg)
                        except json.JSONDecodeError:
                            parsed = None
                        if isinstance(parsed, dict):
                            etype = parsed.get("type")
                            if etype == "response.audio.delta" and parsed.get("delta"):
                                meter.record_audio_out(str(parsed["delta"]))
                            elif etype == "response.done":
                                resp_obj = parsed.get("response") or {}
                                if isinstance(resp_obj, dict) and isinstance(resp_obj.get("usage"), dict):
                                    meter.record_usage_event(resp_obj["usage"])
                                    if await _settle_and_enforce():
                                        break
                        await asyncio.wait_for(websocket.send_text(raw_msg), timeout=15.0)
                        meter.total_messages_out += 1
                except asyncio.CancelledError:
                    pass
                except Exception as exc:
                    logger.debug("[Realtime WS] upstream->client ended: %s", exc)
                finally:
                    stop_event.set()

            upstream_task = asyncio.create_task(_upstream_to_client())

            while not stop_event.is_set():
                remaining_session = max_session_sec - (time.monotonic() - meter.started_at)
                if remaining_session <= 0:
                    await _trigger_cutoff("session_timeout", "实时会话已达最大时长上限", 4008, 408)
                    break
                ev_kind, msg = await _recv_ws_or_stop(
                    websocket, stop_event, min(idle_timeout_sec, max(0.1, remaining_session))
                )
                if ev_kind in {"stopped", "disconnect"}:
                    break
                if ev_kind == "timeout":
                    await _trigger_cutoff("idle_timeout", "空闲连接超时关闭", 4008, 408)
                    break
                if not msg or msg.get("type") == "websocket.disconnect":
                    break

                raw_text = msg.get("text")
                raw_bytes = msg.get("bytes")
                frame_size = len(raw_text.encode("utf-8")) if raw_text is not None else len(raw_bytes or b"")
                now_ts = time.monotonic()
                meter.last_activity_at = now_ts

                if frame_size > max_frame_bytes:
                    await _trigger_cutoff(
                        "frame_too_large",
                        f"单帧体积 ({frame_size} B) 超过限制 ({max_frame_bytes} B)",
                        1009,
                        413,
                    )
                    break
                if not meter.check_mps_allowed(max_mps, now_ts):
                    await _safe_ws_send_json(
                        websocket,
                        {"type": "error", "error": {"code": "rate_limit_exceeded", "message": "消息发送速率超限"}},
                    )
                    if meter.rate_limit_hits >= 5:
                        await _trigger_cutoff("rate_limit_exceeded", "持续超限强制断开", 4029, 429)
                        break
                    continue

                meter.total_messages_in += 1
                if raw_bytes is not None:
                    meter.total_audio_in_bytes += len(raw_bytes)
                    meter.delta_audio_in_bytes += len(raw_bytes)
                    await asyncio.wait_for(upstream_ws.send(raw_bytes), timeout=15.0)
                elif raw_text is not None:
                    try:
                        parsed = fast_loads(raw_text)
                        if isinstance(parsed, dict) and parsed.get("type") == "input_audio_buffer.append":
                            meter.record_audio_in(str(parsed.get("audio") or ""))
                    except ValueError:
                        pass
                    await asyncio.wait_for(upstream_ws.send(raw_text), timeout=15.0)
    except Exception as exc:
        logger.warning("[Realtime WS] session error req=%s: %s", ctx.request_id, exc)
        if final_status_code == 200:
            final_status_code = 502
    finally:
        stop_event.set()
        meter_task.cancel()
        if upstream_task is not None:
            upstream_task.cancel()
        for t in (meter_task, upstream_task):
            if t is not None:
                try:
                    await t
                except (asyncio.CancelledError, Exception):
                    pass
        if upstream_ws is not None:
            try:
                await upstream_ws.close()
            except Exception:
                pass
        # Guaranteed final delta settlement + AuditLog + concurrency release
        # Run in a shielded detached task so ASGI cancellation on client disconnect
        # can NEVER abort the final SQLite/PostgreSQL commit mid-flight.
        async def _finalize_ws_session() -> None:
            try:
                await _settle_incremental_cost(
                    pm_snapshot=pm_snapshot,
                    key_id=key_id,
                    key_budget_cny=key_budget_cny,
                    key_department=key_department,
                    caller_user=caller_user,
                    meter=meter,
                    settle_lock=settle_lock,
                    check_budget=False,
                )
            except Exception as exc:
                logger.warning("[Realtime WS] final settle failed req=%s: %s", ctx.request_id, exc)
            try:
                await _write_realtime_audit_log(
                    ctx=ctx,
                    key_masked=key_masked,
                    key_department=key_department,
                    provider_name=provider_name,
                    key_label=key_label,
                    meter=meter,
                    status_code=final_status_code,
                )
            except Exception as exc:
                logger.warning("[Realtime WS] audit write failed req=%s: %s", ctx.request_id, exc)
            # B-08: Populate final session metrics on ctx and run post-response governance plugins
            # (rate_limit TPM reconciliation, cost_anomaly_guard spend burst tracking, agent_loop_guard)
            try:
                ctx.prompt_tokens = meter.total_input_text_tokens + meter.total_input_audio_tokens
                ctx.completion_tokens = meter.total_output_text_tokens + meter.total_output_audio_tokens
                ctx.cost_cny = meter.total_cost_cny
                ctx.status_code = final_status_code
                ctx.total_ms = max(1, int((time.monotonic() - meter.started_at) * 1000))
                async with AsyncSessionLocal() as post_db:
                    ctx.db = post_db
                    for item in plugin_manager.resolve_active(ctx.api_key):
                        if item.plugin.name in {"rate_limit", "cost_anomaly_guard", "agent_loop_guard"}:
                            try:
                                await item.plugin.after_response(ctx, item.config)
                            except Exception as p_exc:
                                logger.warning(
                                    "[Realtime WS] post-plugin %s failed req=%s: %s",
                                    item.plugin.name,
                                    ctx.request_id,
                                    p_exc,
                                )
            except Exception as exc:
                logger.warning("[Realtime WS] post-plugin hook batch failed req=%s: %s", ctx.request_id, exc)
            finally:
                await auth_quota_plugin._release_reservation_async(ctx)

        fin_task = gateway_kernel.track_task(_finalize_ws_session())
        try:
            await asyncio.shield(fin_task)
        except BaseException:
            pass
        try:
            await websocket.close(code=close_code, reason=close_reason[:100])
        except Exception:
            pass
