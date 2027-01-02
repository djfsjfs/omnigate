from __future__ import annotations

from collections import deque
import time
from typing import Any

from app.core.alerts import alert_dispatcher
from app.core.plugin_engine import BasePlugin, PluginBlockError, PluginContext


class CostAnomalyGuardPlugin(BasePlugin):
    name = "cost_anomaly_guard"
    title = "消费突增异常检测与紧急熔断"
    file_path = "app/plugins/cost_anomaly_guard.py"
    description = "实时监测单个应用在短时间窗口内的消费金额与请求速率突增（防止 Agent 死循环刷爆账单），触发阈值后自动紧急熔断并发送告警。"
    default_priority = 12
    phase = "pre"
    stage = "auth_quota"
    default_fail_mode = "open"
    default_enabled = True
    hooks = ["before_request", "after_response", "on_error"]
    default_error_code = "cost_anomaly_tripped"
    default_error_message = "检测到应用短时消费或调用频次异常突增，已触发紧急熔断保护，请联系管理员解封"
    default_config = {
        "window_seconds": 300,
        "max_window_cost_cny": 50.0,
        "max_window_requests": 500,
        "cooldown_seconds": 300,
    }
    config_schema = [
        {
            "key": "window_seconds",
            "label": "异常检测滑动窗口",
            "type": "integer",
            "unit": "秒",
            "min": 30,
            "max": 3600,
            "step": 30,
            "description": "统计单个应用短时消费和请求频次的滑动窗口时长（默认 300 秒 = 5 分钟）。",
        },
        {
            "key": "max_window_cost_cny",
            "label": "单窗口消费熔断阈值",
            "type": "number",
            "unit": "元",
            "min": 0,
            "max": 100000,
            "step": 1.0,
            "description": "单应用在窗口期内累计消耗达到该金额即自动熔断（0 表示不启用金额突增检测）。",
        },
        {
            "key": "max_window_requests",
            "label": "单窗口请求数突增阈值",
            "type": "integer",
            "unit": "次",
            "min": 0,
            "max": 100000,
            "step": 10,
            "description": "单应用在窗口期内请求次数超过该值即判定为异常死循环并熔断（0 表示不限制）。",
        },
        {
            "key": "cooldown_seconds",
            "label": "熔断自动冷却时长",
            "type": "integer",
            "unit": "秒",
            "min": 30,
            "max": 86400,
            "step": 30,
            "description": "触发紧急熔断后保持拦截的时长，管理员也可在控制台手动一键解封。",
        },
    ]

    def __init__(self) -> None:
        # app_id -> deque[(ts, cost_cny)]
        self._events: dict[int, deque[tuple[float, float]]] = {}
        # app_id -> {"until": monotonic_ts, "reason": str, "app_name": str, "tripped_at": float}
        self._frozen: dict[int, dict[str, Any]] = {}

    def reset(self) -> None:
        self._events.clear()
        self._frozen.clear()

    def unfreeze(self, app_id: int) -> bool:
        existed = self._frozen.pop(app_id, None) is not None
        self._events.pop(app_id, None)
        return existed

    def list_frozen(self) -> list[dict[str, Any]]:
        now = time.monotonic()
        active: list[dict[str, Any]] = []
        expired: list[int] = []
        for app_id, info in self._frozen.items():
            rem = int(info["until"] - now)
            if rem <= 0:
                expired.append(app_id)
            else:
                active.append(
                    {
                        "app_id": app_id,
                        "app_name": info.get("app_name", f"App#{app_id}"),
                        "reason": info.get("reason", ""),
                        "remaining_seconds": rem,
                    }
                )
        for aid in expired:
            self._frozen.pop(aid, None)
            self._events.pop(aid, None)
        return active

    def _prune(self, app_id: int, now: float, window_sec: int) -> deque[tuple[float, float, str]]:
        dq = self._events.get(app_id)
        if dq is None:
            dq = deque()
            self._events[app_id] = dq
        cutoff = now - window_sec
        while dq and dq[0][0] < cutoff:
            dq.popleft()
        return dq

    async def before_request(self, ctx: PluginContext, config: dict[str, Any]) -> str | None:
        if ctx.key_record is None or ctx.extra_params.get("_is_shadow"):
            return None
        app_id = ctx.key_record.id
        app_name = ctx.key_record.name
        now = time.monotonic()

        frozen = self._frozen.get(app_id)
        if frozen is not None:
            rem = int(frozen["until"] - now)
            if rem > 0:
                ctx.add_tag("anomaly_frozen")
                raise PluginBlockError(
                    429,
                    "cost_anomaly_tripped",
                    f"应用「{app_name}」因异常突增已紧急熔断（{frozen['reason']}），剩余冷却 {rem}s",
                    self.name,
                )
            self._frozen.pop(app_id, None)
            self._events.pop(app_id, None)

        window_sec = max(10, int(config.get("window_seconds", 300) or 300))
        max_reqs = int(config.get("max_window_requests", 500) or 0)
        max_cost = float(config.get("max_window_cost_cny", 50.0) or 0.0)
        cooldown = max(10, int(config.get("cooldown_seconds", 300) or 300))

        dq = self._prune(app_id, now, window_sec)
        cur_reqs = len(dq)
        cur_cost = sum(item[1] for item in dq)

        reason = ""
        if max_reqs > 0 and cur_reqs >= max_reqs:
            reason = f"{window_sec}s 内请求 {cur_reqs} 次 ≥ 阈值 {max_reqs}"
        elif max_cost > 0 and cur_cost >= max_cost:
            reason = f"{window_sec}s 内消费 ¥{cur_cost:.4f} ≥ 阈值 ¥{max_cost:.2f}"

        if reason:
            self._frozen[app_id] = {
                "until": now + cooldown,
                "reason": reason,
                "app_name": app_name,
                "tripped_at": now,
            }
            ctx.add_tag("anomaly_frozen")
            alert_dispatcher.fire_and_forget(
                event="security_block",
                dedupe_key=f"anomaly:{app_id}",
                severity="critical",
                title=f"紧急熔断：应用「{app_name}」触发消费突增保护",
                detail=f"{reason}，已自动冻结 {cooldown} 秒以防死循环烧费",
            )
            raise PluginBlockError(
                429,
                "cost_anomaly_tripped",
                f"应用「{app_name}」触发消费突增紧急熔断（{reason}），已冻结 {cooldown}s",
                self.name,
            )

        # Reserve this request slot immediately with request_id so concurrent bursts are counted accurately
        dq.append((now, 0.0, ctx.request_id))
        ctx.extra_params["_anomaly_req_recorded"] = True
        return f"突增检测正常（{window_sec}s 窗口：{cur_reqs + 1}次 / ¥{cur_cost:.4f}）"

    async def after_response(self, ctx: PluginContext, config: dict[str, Any]) -> str | None:
        if ctx.key_record is None or ctx.extra_params.get("_is_shadow"):
            return None
        cost = float(ctx.cost_cny or 0.0)
        app_id = ctx.key_record.id
        now = time.monotonic()
        window_sec = max(10, int(config.get("window_seconds", 300) or 300))
        if "anomaly_frozen" in ctx.tags or (("blocked" in ctx.tags or ctx.status_code >= 400) and cost <= 0):
            # Remove provisional slot for downstream-blocked/non-billable failed requests
            if ctx.extra_params.get("_anomaly_req_recorded"):
                dq = self._events.get(app_id)
                if dq:
                    for idx in range(len(dq) - 1, -1, -1):
                        if dq[idx][2] == ctx.request_id:
                            del dq[idx]
                            break
            return None
        dq = self._prune(app_id, now, window_sec)
        if ctx.extra_params.get("_anomaly_req_recorded"):
            # Attach actual billed cost to this exact request_id slot (including billable HTTP 499 streams)
            updated = False
            for idx in range(len(dq) - 1, -1, -1):
                ts_i, c_i, rid_i = dq[idx]
                if rid_i == ctx.request_id:
                    dq[idx] = (ts_i, c_i + cost, rid_i)
                    updated = True
                    break
            if not updated and cost > 0:
                dq.append((now, cost, ctx.request_id))
        else:
            dq.append((now, cost, ctx.request_id))
        return None

    async def on_error(self, ctx: PluginContext, error: Exception, config: dict[str, Any]) -> str | None:
        if ctx.key_record is None or ctx.extra_params.get("_is_shadow"):
            return None
        if float(ctx.cost_cny or 0.0) > 0:
            return None
        if ctx.extra_params.get("_anomaly_req_recorded"):
            dq = self._events.get(ctx.key_record.id)
            if dq:
                for idx in range(len(dq) - 1, -1, -1):
                    if dq[idx][2] == ctx.request_id:
                        del dq[idx]
                        break
            ctx.extra_params.pop("_anomaly_req_recorded", None)
        return None
