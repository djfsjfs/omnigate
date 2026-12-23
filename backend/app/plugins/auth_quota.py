from __future__ import annotations

from datetime import datetime, timezone
import ipaddress
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import selectinload

from app.core.concurrency import concurrency_limiter
from app.core.plugin_engine import BasePlugin, PluginBlockError, PluginContext
from app.db.models import VirtualKey


def _is_ip_allowed(client_ip: str, raw_whitelist: str) -> bool:
    entries = [e.strip() for e in raw_whitelist.replace("\n", ",").split(",") if e.strip()]
    if not entries:
        return True
    if not client_ip:
        return False
    try:
        addr = ipaddress.ip_address(client_ip.strip())
    except ValueError:
        return False
    for item in entries:
        if item == "*":
            return True
        try:
            if "/" in item:
                if addr in ipaddress.ip_network(item, strict=False):
                    return True
            else:
                if addr == ipaddress.ip_address(item):
                    return True
        except ValueError:
            continue
    return False


def maybe_reset_periodic_budget(key_rec: VirtualKey, now: datetime | None = None) -> bool:
    """Auto-reset used_cny when crossing a UTC day ('daily') or UTC month ('monthly') boundary."""
    period = (getattr(key_rec, "budget_period", None) or "total").strip().lower()
    if period not in {"daily", "monthly"}:
        return False
    cur = now or datetime.now(timezone.utc)
    if cur.tzinfo is None:
        cur = cur.replace(tzinfo=timezone.utc)
    anchor = key_rec.budget_reset_at or key_rec.created_at
    if anchor is None:
        key_rec.budget_reset_at = cur
        return True
    if anchor.tzinfo is None:
        anchor = anchor.replace(tzinfo=timezone.utc)
    should_reset = (
        (period == "daily" and anchor.date() < cur.date())
        or (period == "monthly" and (anchor.year, anchor.month) < (cur.year, cur.month))
    )
    if should_reset:
        key_rec.used_cny = 0.0
        key_rec.budget_reset_at = cur
        return True
    return False


class AuthQuotaPlugin(BasePlugin):
    name = "auth_quota"
    title = "应用鉴权与预算校验"
    file_path = "app/plugins/auth_quota.py"
    description = "校验应用 App Key 合法性、启用状态以及剩余人民币预算，不通过直接 401/402/403 拦截。"
    default_priority = 10
    phase = "pre"
    default_fail_mode = "closed"
    default_enabled = True
    hooks = ["before_request", "after_response", "on_error"]
    default_error_code = "invalid_api_key"
    default_error_message = "应用鉴权失败或预算不足，请检查 App Key 状态与剩余额度"
    default_config = {
        "check_budget": True,
        "reject_disabled_key": True,
        "enforce_model_whitelist": True,
        "min_reserve_cny": 0.0005,
    }
    config_schema = [
        {
            "key": "check_budget",
            "label": "校验应用预算",
            "type": "boolean",
            "description": "开启后，应用累计消耗达到预算上限时返回 402 拦截。",
        },
        {
            "key": "reject_disabled_key",
            "label": "拦截已禁用应用",
            "type": "boolean",
            "description": "开启后，在「应用管理」中被禁用的应用调用直接返回 401。",
        },
        {
            "key": "enforce_model_whitelist",
            "label": "校验模型访问白名单",
            "type": "boolean",
            "description": "开启后，仅允许调用该应用授权范围内的模型（* 代表全部）。",
        },
        {
            "key": "min_reserve_cny",
            "label": "并发预冻结保底金额",
            "type": "number",
            "unit": "元",
            "min": 0,
            "max": 10,
            "step": 0.0005,
            "description": "高并发请求进入时为每笔在途请求原子预冻结的保底金额，响应结束后按实际费用结算并释放，防止并发超支。",
        },
    ]

    def __init__(self) -> None:
        # app_id -> {request_id: reserved_cny}
        self._inflight: dict[int, dict[str, float]] = {}

    def reset_reservations(self) -> None:
        self._inflight.clear()

    def get_inflight_reserved(self, app_id: int) -> float:
        return sum(self._inflight.get(app_id, {}).values())

    def _release_reservation(self, ctx: PluginContext) -> None:
        if ctx.key_record is not None and ctx.concurrency_acquired:
            concurrency_limiter.release(ctx.key_record.id, ctx.request_id)
            ctx.concurrency_acquired = False
        if ctx.key_record is None or ctx.reserved_budget_cny <= 0:
            return
        bucket = self._inflight.get(ctx.key_record.id)
        if bucket:
            bucket.pop(ctx.request_id, None)
            if not bucket:
                self._inflight.pop(ctx.key_record.id, None)
        ctx.reserved_budget_cny = 0.0

    def release_for_ctx(self, ctx: PluginContext) -> None:
        self._release_reservation(ctx)

    async def before_request(self, ctx: PluginContext, config: dict[str, Any]) -> str | None:
        if not ctx.api_key:
            raise PluginBlockError(401, "missing_api_key", "缺少 Authorization Bearer 虚拟 API Key", self.name)

        if ctx.db is None:
            raise PluginBlockError(500, "db_unavailable", "数据库会话不可用", self.name)

        result = await ctx.db.execute(
            select(VirtualKey)
            .options(selectinload(VirtualKey.model_grants))
            .where(VirtualKey.key_value == ctx.api_key)
        )
        key_rec = result.scalar_one_or_none()
        if key_rec is None:
            raise PluginBlockError(401, "invalid_api_key", "无效的应用 App Key", self.name)

        if config.get("reject_disabled_key", True) and not key_rec.active:
            raise PluginBlockError(401, "key_disabled", f"应用「{key_rec.name}」已被禁用", self.name)

        # Expiration check (#6)
        if key_rec.expires_at is not None:
            exp = key_rec.expires_at
            if exp.tzinfo is None:
                exp = exp.replace(tzinfo=timezone.utc)
            if exp <= datetime.now(timezone.utc):
                raise PluginBlockError(401, "app_key_expired", f"应用「{key_rec.name}」的 App Key 已过期", self.name)

        # IP / CIDR whitelist check (#6)
        if (key_rec.ip_whitelist or "").strip() and ctx.client_ip:
            if not _is_ip_allowed(ctx.client_ip, key_rec.ip_whitelist):
                raise PluginBlockError(
                    403,
                    "ip_not_allowed",
                    f"来源 IP ({ctx.client_ip}) 不在应用「{key_rec.name}」的访问白名单内",
                    self.name,
                )

        if maybe_reset_periodic_budget(key_rec):
            await ctx.db.commit()

        grants = list(key_rec.model_grants or [])
        matched_grant = next((g for g in grants if g.model_name == ctx.logical_model), None)

        if config.get("enforce_model_whitelist", True):
            access_mode = (getattr(key_rec, "model_access_mode", None) or "all").strip().lower()
            if access_mode == "restricted":
                if matched_grant is None or not matched_grant.enabled:
                    raise PluginBlockError(
                        403,
                        "model_not_allowed",
                        f"应用「{key_rec.name}」未获得模型「{ctx.logical_model}」的访问授权",
                        self.name,
                    )
            else:
                # Backward compatibility: if legacy allowed_models was restricted and no explicit all-mode grant overrides
                allowed = [m.strip() for m in (key_rec.allowed_models or "*").split(",") if m.strip()]
                if allowed and "*" not in allowed and ctx.logical_model not in allowed and not grants:
                    raise PluginBlockError(
                        403,
                        "model_not_allowed",
                        f"应用「{key_rec.name}」未获得模型「{ctx.logical_model}」的访问授权",
                        self.name,
                    )

        # In-flight concurrency protection (#2)
        max_conc = int(getattr(key_rec, "max_concurrency", 0) or 0)
        ok_conc, cur_conc = concurrency_limiter.acquire(key_rec.id, ctx.request_id, max_conc)
        if not ok_conc:
            raise PluginBlockError(
                429,
                "concurrency_limit_exceeded",
                f"应用「{key_rec.name}」并发请求数已达上限（在途 {cur_conc} / 上限 {max_conc}），请稍后重试",
                self.name,
            )
        ctx.concurrency_acquired = True

        inflight = self.get_inflight_reserved(key_rec.id)
        remaining = key_rec.budget_cny - key_rec.used_cny - inflight
        if config.get("check_budget", True):
            if remaining <= 0:
                concurrency_limiter.release(key_rec.id, ctx.request_id)
                ctx.concurrency_acquired = False
                raise PluginBlockError(
                    402,
                    "budget_exceeded",
                    f"应用「{key_rec.name}」预算已耗尽或已被并发在途请求占满（已用 ¥{key_rec.used_cny:.4f} + 在途 ¥{inflight:.4f} / 上限 ¥{key_rec.budget_cny:.2f}）",
                    self.name,
                )
            min_reserve = max(0.0, float(config.get("min_reserve_cny", 0.0005) or 0.0))
            if min_reserve > 0:
                reserve_amt = min(remaining, min_reserve)
                self._inflight.setdefault(key_rec.id, {})[ctx.request_id] = reserve_amt
                ctx.reserved_budget_cny = reserve_amt

        ctx.key_record = key_rec
        ctx.model_grant = matched_grant if (matched_grant and matched_grant.enabled) else None
        grant_note = " · 含专属限流" if (
            ctx.model_grant
            and (ctx.model_grant.rpm_limit_override is not None or ctx.model_grant.tpm_limit_override is not None)
        ) else ""
        conc_note = f" · 并发 {cur_conc}/{max_conc}" if max_conc > 0 else ""
        return f"鉴权通过：{key_rec.name}（可用预算 ¥{max(0.0, remaining):.2f}{grant_note}{conc_note}）"

    async def after_response(self, ctx: PluginContext, config: dict[str, Any]) -> str | None:
        self._release_reservation(ctx)
        return None

    async def on_error(self, ctx: PluginContext, error: Exception, config: dict[str, Any]) -> str | None:
        self._release_reservation(ctx)
        return None
