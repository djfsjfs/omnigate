from __future__ import annotations

from collections import deque
from datetime import datetime, timedelta, timezone
import time
from typing import Any

from sqlalchemy import or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.core.plugin_engine import BasePlugin, PluginBlockError, PluginContext
from app.db.models import EndUserQuota


def _business_tz() -> timezone:
    return timezone(timedelta(hours=int(settings.omnigate_timezone_offset_hours)))


def _business_period_bounds(cur_utc: datetime) -> tuple[datetime, datetime]:
    tz = _business_tz()
    cur_local = cur_utc.astimezone(tz)
    day_start_utc = cur_local.replace(hour=0, minute=0, second=0, microsecond=0).astimezone(timezone.utc)
    month_start_utc = cur_local.replace(day=1, hour=0, minute=0, second=0, microsecond=0).astimezone(timezone.utc)
    return day_start_utc, month_start_utc


def maybe_reset_end_user_quota(rec: EndUserQuota, now: datetime | None = None) -> bool:
    cur = now or datetime.now(timezone.utc)
    if cur.tzinfo is None:
        cur = cur.replace(tzinfo=timezone.utc)
    day_start_utc, month_start_utc = _business_period_bounds(cur)
    changed = False

    d_anchor = rec.daily_reset_at or rec.created_at
    if d_anchor is None:
        rec.daily_reset_at = cur
        changed = True
    else:
        if d_anchor.tzinfo is None:
            d_anchor = d_anchor.replace(tzinfo=timezone.utc)
        if d_anchor < day_start_utc:
            rec.used_daily_cny = 0.0
            rec.daily_reset_at = cur
            changed = True

    m_anchor = rec.monthly_reset_at or rec.created_at
    if m_anchor is None:
        rec.monthly_reset_at = cur
        changed = True
    else:
        if m_anchor.tzinfo is None:
            m_anchor = m_anchor.replace(tzinfo=timezone.utc)
        if m_anchor < month_start_utc:
            rec.used_monthly_cny = 0.0
            rec.monthly_reset_at = cur
            changed = True

    return changed


async def atomic_reset_end_user_quota(
    db: AsyncSession, rec: EndUserQuota, now: datetime | None = None
) -> bool:
    """Concurrency-safe conditional SQL reset so parallel requests crossing midnight never wipe each other's spend."""
    cur = now or datetime.now(timezone.utc)
    if cur.tzinfo is None:
        cur = cur.replace(tzinfo=timezone.utc)
    day_start_utc, month_start_utc = _business_period_bounds(cur)
    changed = False
    attempted = False

    d_anchor = rec.daily_reset_at or rec.created_at
    if d_anchor is not None and d_anchor.tzinfo is None:
        d_anchor = d_anchor.replace(tzinfo=timezone.utc)
    if d_anchor is None or d_anchor < day_start_utc:
        attempted = True
        res_d = await db.execute(
            update(EndUserQuota)
            .where(
                EndUserQuota.id == rec.id,
                or_(EndUserQuota.daily_reset_at.is_(None), EndUserQuota.daily_reset_at < day_start_utc),
            )
            .values(used_daily_cny=0.0, daily_reset_at=cur)
            .execution_options(synchronize_session=False)
        )
        if (res_d.rowcount or 0) > 0:
            changed = True

    m_anchor = rec.monthly_reset_at or rec.created_at
    if m_anchor is not None and m_anchor.tzinfo is None:
        m_anchor = m_anchor.replace(tzinfo=timezone.utc)
    if m_anchor is None or m_anchor < month_start_utc:
        attempted = True
        res_m = await db.execute(
            update(EndUserQuota)
            .where(
                EndUserQuota.id == rec.id,
                or_(EndUserQuota.monthly_reset_at.is_(None), EndUserQuota.monthly_reset_at < month_start_utc),
            )
            .values(used_monthly_cny=0.0, monthly_reset_at=cur)
            .execution_options(synchronize_session=False)
        )
        if (res_m.rowcount or 0) > 0:
            changed = True

    if changed:
        await db.commit()
        await db.refresh(rec)
    elif attempted:
        # B16: Another concurrent request won the period reset race; refresh to avoid stale yesterday spend
        await db.refresh(rec)
    return changed


async def deduct_end_user_quota(db: AsyncSession, user_id: str, cost_cny: float) -> None:
    uid = (user_id or "").strip()
    if not uid or cost_cny <= 0:
        return
    res = await db.execute(
        update(EndUserQuota)
        .where(EndUserQuota.user_id == uid, EndUserQuota.enabled.is_(True))
        .values(
            used_daily_cny=EndUserQuota.used_daily_cny + cost_cny,
            used_monthly_cny=EndUserQuota.used_monthly_cny + cost_cny,
        )
        .execution_options(synchronize_session=False)
    )
    if (res.rowcount or 0) == 0:
        from app.plugins import end_user_quota_plugin

        end_user_quota_plugin.record_default_daily_spend(uid, cost_cny)


class EndUserQuotaPlugin(BasePlugin):
    name = "end_user_quota"
    title = "终端用户级日/月限额与 RPM 管控"
    file_path = "app/plugins/end_user_quota.py"
    description = "基于请求头 X-OmniGate-User 对单个内部员工或终端客户实施日/月预算硬上限与独立 RPM 限流，防止单用户刷爆共享应用 Key 配额。"
    default_priority = 11
    phase = "pre"
    stage = "auth_quota"
    default_fail_mode = "closed"
    default_enabled = True
    hooks = ["before_request"]
    default_error_code = "end_user_budget_exceeded"
    default_error_message = "当前终端用户配额或频率已达上限，请联系管理员提额"
    default_config = {
        "default_daily_budget_cny": 0.0,
        "default_rpm_limit": 0,
    }
    config_schema = [
        {
            "key": "default_daily_budget_cny",
            "label": "未单独配置用户的默认日预算上限（0=不限）",
            "type": "number",
            "unit": "元",
            "min": 0,
            "max": 10000,
            "step": 1.0,
            "description": "当请求携带 X-OmniGate-User 但未在终端用户配额表中单独配置时，可启用统一默认日限额。",
        },
        {
            "key": "default_rpm_limit",
            "label": "未单独配置用户的默认 RPM 限流（0=不限）",
            "type": "integer",
            "unit": "次/分",
            "min": 0,
            "max": 10000,
            "step": 5,
            "description": "对携带 X-OmniGate-User 的普通用户实施每分钟最大请求数限制。",
        },
    ]

    _MAX_TRACKED_USERS = 10_000

    def __init__(self) -> None:
        self._rpm_buckets: dict[str, deque[float]] = {}
        self._default_daily_spend: dict[str, tuple[str, float]] = {}

    def reset(self) -> None:
        self._rpm_buckets.clear()
        self._default_daily_spend.clear()

    @staticmethod
    def _today_key() -> str:
        return datetime.now(_business_tz()).strftime("%Y-%m-%d")

    def record_default_daily_spend(self, user_id: str, cost_cny: float) -> None:
        uid = (user_id or "").strip()
        if not uid or cost_cny <= 0:
            return
        today = self._today_key()
        if len(self._default_daily_spend) >= self._MAX_TRACKED_USERS and uid not in self._default_daily_spend:
            stale = [k for k, (d, _) in self._default_daily_spend.items() if d != today]
            for k in stale:
                self._default_daily_spend.pop(k, None)
            if len(self._default_daily_spend) >= self._MAX_TRACKED_USERS:
                self._default_daily_spend.pop(next(iter(self._default_daily_spend)), None)
        day, prev = self._default_daily_spend.get(uid, (today, 0.0))
        self._default_daily_spend[uid] = (today, (prev if day == today else 0.0) + float(cost_cny))

    def _get_default_daily_spend(self, user_id: str) -> float:
        today = self._today_key()
        entry = self._default_daily_spend.get(user_id)
        if not entry or entry[0] != today:
            self._default_daily_spend.pop(user_id, None)
            return 0.0
        return entry[1]

    def _consume_rpm(self, user_id: str, limit: int) -> tuple[bool, int]:
        now = time.monotonic()
        cutoff = now - 60.0
        if len(self._rpm_buckets) >= self._MAX_TRACKED_USERS and user_id not in self._rpm_buckets:
            stale_keys = [k for k, d in self._rpm_buckets.items() if not d or d[-1] < cutoff]
            for k in stale_keys:
                self._rpm_buckets.pop(k, None)
            if len(self._rpm_buckets) >= self._MAX_TRACKED_USERS:
                self._rpm_buckets.pop(next(iter(self._rpm_buckets)), None)
        dq = self._rpm_buckets.get(user_id)
        if dq is None:
            dq = deque()
            self._rpm_buckets[user_id] = dq
        while dq and dq[0] < cutoff:
            dq.popleft()
        if len(dq) >= limit:
            return False, len(dq)
        dq.append(now)
        return True, len(dq)

    async def before_request(self, ctx: PluginContext, config: dict[str, Any]) -> str | None:
        if ctx.extra_params.get("_is_shadow"):
            return None
        uid = (ctx.caller_user or "").strip()
        if not uid or ctx.db is None:
            return None

        rec = (
            await ctx.db.execute(
                select(EndUserQuota).where(EndUserQuota.user_id == uid, EndUserQuota.enabled.is_(True))
            )
        ).scalar_one_or_none()

        rpm_limit = int(config.get("default_rpm_limit", 0) or 0)
        default_daily_cap = float(config.get("default_daily_budget_cny", 0.0) or 0.0)
        if rec is not None:
            await atomic_reset_end_user_quota(ctx.db, rec)
            if rec.rpm_limit > 0:
                rpm_limit = rec.rpm_limit
            if rec.daily_budget_cny > 0 and rec.used_daily_cny >= rec.daily_budget_cny:
                raise PluginBlockError(
                    402,
                    "end_user_budget_exceeded",
                    f"用户「{uid}」今日消费已达上限（¥{rec.used_daily_cny:.4f} / ¥{rec.daily_budget_cny:.2f}）",
                    self.name,
                )
            if rec.monthly_budget_cny > 0 and rec.used_monthly_cny >= rec.monthly_budget_cny:
                raise PluginBlockError(
                    402,
                    "end_user_budget_exceeded",
                    f"用户「{uid}」本月消费已达上限（¥{rec.used_monthly_cny:.4f} / ¥{rec.monthly_budget_cny:.2f}）",
                    self.name,
                )
        elif default_daily_cap > 0:
            used_today = self._get_default_daily_spend(uid)
            if used_today >= default_daily_cap:
                raise PluginBlockError(
                    402,
                    "end_user_budget_exceeded",
                    f"用户「{uid}」今日消费已达默认上限（¥{used_today:.4f} / ¥{default_daily_cap:.2f}）",
                    self.name,
                )

        if rpm_limit > 0:
            from app.core.cluster import cluster_manager

            if cluster_manager.is_distributed:
                try:
                    cur_cnt = await cluster_manager.sliding_window_count(f"eu_rpm:{uid}", window_seconds=60)
                    if cur_cnt >= rpm_limit:
                        allowed, cur_rpm = False, cur_cnt
                    else:
                        cur_rpm = await cluster_manager.sliding_window_hit(
                            f"eu_rpm:{uid}",
                            window_seconds=60,
                            member_id=ctx.request_id,
                        )
                        allowed = True
                except Exception:
                    allowed, cur_rpm = self._consume_rpm(uid, rpm_limit)
            else:
                allowed, cur_rpm = self._consume_rpm(uid, rpm_limit)
            if not allowed:
                raise PluginBlockError(
                    429,
                    "end_user_rpm_exceeded",
                    f"用户「{uid}」每分钟调用已达上限（{cur_rpm}/{rpm_limit} RPM），请稍后重试",
                    self.name,
                )

        return (
            f"终端用户「{uid}」配额正常"
            + (f"（今日 ¥{rec.used_daily_cny:.4f}/¥{rec.daily_budget_cny:.2f}）" if rec and rec.daily_budget_cny > 0 else "")
        )
