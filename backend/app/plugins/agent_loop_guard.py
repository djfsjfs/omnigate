from __future__ import annotations

from collections import deque
import hashlib
import json
import time
from typing import Any

from app.core.alerts import alert_dispatcher
from app.core.plugin_engine import BasePlugin, PluginBlockError, PluginContext


def _extract_loop_signature(messages: list[dict[str, Any]]) -> str:
    """Build a deterministic fingerprint for the latest step in an Agent loop.

    B8: Only inspect assistant tool_calls when the trailing turn is actually a
    tool-execution step (tail is role='tool' preceded by assistant tool_calls,
    or tail itself is assistant tool_calls). Normal follow-up user turns must
    fingerprint the trailing user message so historical tool calls never false-block.
    """
    if not messages:
        return ""

    tail_role = messages[-1].get("role")
    # BB5: Claude Code appends a trailing <system-reminder> user text block right after tool_result;
    # treat [..., assistant(tool_calls), tool+, user] as a tool-execution step too so repeated reminders don't false-block.
    trailing_user_after_tool = tail_role == "user" and len(messages) >= 2 and messages[-2].get("role") == "tool"
    if (
        tail_role == "tool"
        or trailing_user_after_tool
        or (tail_role == "assistant" and isinstance(messages[-1].get("tool_calls"), list) and messages[-1]["tool_calls"])
    ):
        idx = len(messages) - (2 if trailing_user_after_tool else 1)
        while idx >= 0 and messages[idx].get("role") == "tool":
            idx -= 1
        if idx >= 0 and messages[idx].get("role") == "assistant":
            tcs = messages[idx].get("tool_calls")
            if isinstance(tcs, list) and tcs:
                normalized = []
                for tc in tcs:
                    if isinstance(tc, dict):
                        fn = tc.get("function") or {}
                        normalized.append(
                            {
                                "name": str(fn.get("name") or ""),
                                "arguments": str(fn.get("arguments") or "").strip(),
                            }
                        )
                if normalized:
                    raw = "tool:" + json.dumps(normalized, ensure_ascii=False, sort_keys=True)
                    if trailing_user_after_tool:
                        c = messages[-1].get("content")
                        u_txt = c.strip() if isinstance(c, str) else ""
                        if u_txt:
                            raw += "|user:" + u_txt[:200]
                    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]

    for msg in reversed(messages):
        if msg.get("role") == "user":
            c = msg.get("content")
            if isinstance(c, str):
                txt = c.strip()
            elif isinstance(c, list):
                txt = " ".join(
                    str(p.get("text") or "")
                    for p in c
                    if isinstance(p, dict) and p.get("type") in {"text", "input_text"}
                ).strip()
            else:
                txt = ""
            if txt:
                return "user:" + hashlib.sha256(txt.encode("utf-8")).hexdigest()[:16]
            break
    return ""


class AgentLoopGuardPlugin(BasePlugin):
    name = "agent_loop_guard"
    title = "Agent 死循环与单链路预算熔断"
    file_path = "app/plugins/agent_loop_guard.py"
    description = "基于 X-OmniGate-Trace-Id 追踪 Agent 多步执行链路，当单链路步数、累计费用或连续重复工具调用/提问超过阈值时立即熔断，防止 Agent 失控烧钱。"
    default_priority = 18
    phase = "pre"
    stage = "rate_guard"
    default_fail_mode = "closed"
    default_enabled = True
    hooks = ["before_request", "after_response", "on_error"]
    default_error_code = "agent_loop_detected"
    default_error_message = "检测到 Agent 疑似陷入死循环或单链路预算超限，已自动熔断保护"
    default_config = {
        "window_seconds": 300,
        "max_steps_per_trace": 25,
        "max_cost_per_trace_cny": 5.0,
        "max_repeated_tool_calls": 4,
        "fallback_to_user_session": False,
    }
    config_schema = [
        {
            "key": "window_seconds",
            "label": "链路滑动统计窗口",
            "type": "integer",
            "unit": "秒",
            "min": 30,
            "max": 3600,
            "step": 30,
            "description": "在此滑动时间窗口内累计同一 Trace ID 的步数、费用与重复调用次数。",
        },
        {
            "key": "max_steps_per_trace",
            "label": "单 Trace 最大调用步数 (0=不限)",
            "type": "integer",
            "unit": "步",
            "min": 0,
            "max": 500,
            "step": 5,
            "description": "同一 X-OmniGate-Trace-Id 在窗口内调用超过该步数时返回 429 熔断。",
        },
        {
            "key": "max_cost_per_trace_cny",
            "label": "单 Trace 最大累计费用 (0=不限)",
            "type": "number",
            "unit": "元",
            "min": 0,
            "max": 1000,
            "step": 0.5,
            "description": "同一 Agent 任务链路累计消耗超过该人民币上限时自动熔断。",
        },
        {
            "key": "max_repeated_tool_calls",
            "label": "连续相同工具/提问最大重复次数 (0=不限)",
            "type": "integer",
            "unit": "次",
            "min": 0,
            "max": 50,
            "step": 1,
            "description": "同一链路中连续出现完全相同的工具调用参数或用户提问达到该次数时，判定为死循环并熔断。",
        },
        {
            "key": "fallback_to_user_session",
            "label": "无 Trace ID 时按 X-OmniGate-User 聚合检测",
            "type": "boolean",
            "description": "关闭时仅对携带 X-OmniGate-Trace-Id 或 traceparent 的 Agent 链路生效；开启后对带 User 标识的请求同样检测。",
        },
    ]

    _MAX_TRACKED_TRACES = 5000

    def __init__(self) -> None:
        # trace_key -> deque[(monotonic_ts, cost_cny, signature, request_id)]
        self._traces: dict[str, deque[tuple[float, float, str, str]]] = {}

    def reset(self) -> None:
        self._traces.clear()

    def _resolve_trace_key(self, ctx: PluginContext, config: dict[str, Any]) -> str | None:
        trace_id = (ctx.caller_trace_id or "").strip()
        if trace_id:
            # Normalize W3C traceparent ("00-<32hex trace-id>-<16hex parent-span-id>-<flags>")
            # so every step in an OpenTelemetry Agent trace shares the same trace key.
            parts = trace_id.split("-")
            if len(parts) == 4 and len(parts[1]) == 32 and len(parts[2]) == 16:
                try:
                    int(parts[1], 16)
                    int(parts[2], 16)
                    trace_id = parts[1].lower()
                except ValueError:
                    pass
        if not trace_id and bool(config.get("fallback_to_user_session", False)):
            u = (ctx.caller_user or "").strip()
            if u:
                trace_id = f"user:{u}"
        if not trace_id:
            return None
        app_part = str(ctx.key_record.id) if ctx.key_record is not None else (ctx.api_key[:16] or "anon")
        return f"{app_part}::{trace_id}"

    def _prune(self, tkey: str, now: float, window_sec: float) -> deque[tuple[float, float, str, str]]:
        if len(self._traces) > 1000:
            stale = [k for k, q in list(self._traces.items()) if not q or (now - q[-1][0]) > window_sec]
            for sk in stale:
                self._traces.pop(sk, None)
            if len(self._traces) > self._MAX_TRACKED_TRACES:
                overflow = len(self._traces) - self._MAX_TRACKED_TRACES
                oldest = sorted(self._traces.items(), key=lambda kv: kv[1][-1][0] if kv[1] else 0.0)[:overflow]
                for ok, _ in oldest:
                    self._traces.pop(ok, None)
        dq = self._traces.get(tkey)
        if dq is None:
            return deque()
        while dq and (now - dq[0][0]) > window_sec:
            dq.popleft()
        if not dq:
            self._traces.pop(tkey, None)
        return dq

    async def before_request(self, ctx: PluginContext, config: dict[str, Any]) -> str | None:
        if ctx.extra_params.get("_is_shadow") or ctx.extra_params.get("_is_batch"):
            return None
        tkey = self._resolve_trace_key(ctx, config)
        if not tkey:
            return None

        window_sec = max(30.0, float(config.get("window_seconds", 300) or 300))
        max_steps = max(0, int(config.get("max_steps_per_trace", 25) or 0))
        max_cost = max(0.0, float(config.get("max_cost_per_trace_cny", 5.0) or 0.0))
        max_repeat = max(0, int(config.get("max_repeated_tool_calls", 4) or 0))

        now = time.monotonic()
        dq = self._prune(tkey, now, window_sec)
        sig = _extract_loop_signature(ctx.messages)
        ctx.extra_params["_agent_loop_key"] = tkey
        ctx.extra_params["_agent_loop_sig"] = sig

        steps_so_far = len(dq)
        cost_so_far = sum(item[1] for item in dq)

        # 1. Max steps check
        if max_steps > 0 and steps_so_far >= max_steps:
            ctx.add_tag("agent_loop_blocked")
            msg = f"Agent 链路 {ctx.caller_trace_id or tkey} 在 {int(window_sec)}s 内已达最大步数上限 ({steps_so_far}/{max_steps})，已自动熔断"
            alert_dispatcher.fire_and_forget(
                event="security_block",
                dedupe_key=f"agent_loop_steps:{tkey}",
                severity="warning",
                title="Agent 死循环熔断（步数超限）",
                detail=msg,
            )
            raise PluginBlockError(429, "agent_loop_max_steps", msg, self.name)

        # 2. Max cost per trace check
        if max_cost > 0 and cost_so_far >= max_cost:
            ctx.add_tag("agent_loop_blocked")
            msg = f"Agent 链路 {ctx.caller_trace_id or tkey} 累计消耗 ¥{cost_so_far:.4f} 已达单链路预算上限 ¥{max_cost:.2f}，已自动熔断"
            alert_dispatcher.fire_and_forget(
                event="security_block",
                dedupe_key=f"agent_loop_cost:{tkey}",
                severity="warning",
                title="Agent 死循环熔断（单链路预算超限）",
                detail=msg,
            )
            raise PluginBlockError(429, "agent_loop_max_cost", msg, self.name)

        # 3. Consecutive identical tool call / prompt repetition check
        if max_repeat > 0 and sig:
            trailing_same = 0
            for _, _, prev_sig, _ in reversed(dq):
                if prev_sig == sig:
                    trailing_same += 1
                else:
                    break
            if trailing_same + 1 >= max_repeat:
                ctx.add_tag("agent_loop_blocked")
                msg = f"Agent 链路 {ctx.caller_trace_id or tkey} 连续 {trailing_same + 1} 次触发完全相同的工具调用/提问（阈值 {max_repeat}），疑似陷入死循环，已自动熔断"
                alert_dispatcher.fire_and_forget(
                    event="security_block",
                    dedupe_key=f"agent_loop_repeat:{tkey}",
                    severity="warning",
                    title="Agent 死循环熔断（重复调用）",
                    detail=msg,
                )
                raise PluginBlockError(429, "agent_loop_repeated_call", msg, self.name)

        # Record step provisionally with request_id so concurrent requests settle accurately
        # and failed retries / cache hits can roll back cleanly.
        dq.append((now, 0.0, sig, ctx.request_id))
        self._traces[tkey] = dq
        return f"Agent 链路放行（第 {len(dq)} 步，累计 ¥{cost_so_far:.4f}）"

    def _rollback_provisional(self, tkey: str, request_id: str) -> None:
        dq = self._traces.get(tkey)
        if not dq:
            return
        for idx in range(len(dq) - 1, -1, -1):
            if dq[idx][3] == request_id:
                del dq[idx]
                break
        if not dq:
            self._traces.pop(tkey, None)

    async def after_response(self, ctx: PluginContext, config: dict[str, Any]) -> str | None:
        tkey = ctx.extra_params.get("_agent_loop_key")
        if not tkey:
            return None
        cost = float(ctx.cost_cny or 0.0)
        # B8: Roll back provisional step only on non-billable failed/blocked requests (so 502/429 retries don't deadlock),
        # while keeping 200 OK steps (including cache hits) counted so identical Agent loops still trip!
        if ctx.status_code >= 400 and cost <= 0:
            self._rollback_provisional(tkey, ctx.request_id)
            return None
        if cost <= 0:
            return None
        dq = self._traces.get(tkey)
        if dq is not None:
            for idx in range(len(dq) - 1, -1, -1):
                ts, prev_c, sig, rid = dq[idx]
                if rid == ctx.request_id:
                    dq[idx] = (ts, prev_c + cost, sig, rid)
                    return None
        # Entry was pruned during long request; record billed cost at current time
        sig = str(ctx.extra_params.get("_agent_loop_sig") or "")
        self._traces.setdefault(tkey, deque()).append((time.monotonic(), cost, sig, ctx.request_id))
        return None

    async def on_error(self, ctx: PluginContext, error: Exception, config: dict[str, Any]) -> str | None:
        tkey = ctx.extra_params.get("_agent_loop_key")
        if not tkey:
            return None
        if float(ctx.cost_cny or 0.0) <= 0:
            self._rollback_provisional(tkey, ctx.request_id)
        return None
