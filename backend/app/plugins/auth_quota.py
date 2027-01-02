from __future__ import annotations

from datetime import datetime, timedelta, timezone
import ipaddress
from typing import Any

from sqlalchemy import or_, select, update
from sqlalchemy.orm import selectinload

from app.core.concurrency import concurrency_limiter
from app.config import settings
from app.core.finops_reports import maybe_reset_department_budget
from app.core.plugin_engine import BasePlugin, PluginBlockError, PluginContext
from app.core.security import hash_app_key
from app.db.models import DepartmentBudget, VirtualKey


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


def _current_period_start_utc(period: str, cur_utc: datetime) -> datetime | None:
    biz_tz = timezone(timedelta(hours=float(settings.omnigate_timezone_offset_hours)))
    cur_local = cur_utc.astimezone(biz_tz)
    if period == "daily":
        start_local = cur_local.replace(hour=0, minute=0, second=0, microsecond=0)
        return start_local.astimezone(timezone.utc)
    if period == "monthly":
        start_local = cur_local.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        return start_local.astimezone(timezone.utc)
    return None


async def _atomic_reset_periodic_budget(db: Any, model_cls: type[Any], rec: Any) -> bool:
    """Atomically reset periodic budget via conditional SQL UPDATE to prevent concurrent double-resets."""
    period = (getattr(rec, "budget_period", None) or "total").strip().lower()
    if period not in {"daily", "monthly"}:
        return False
    cur = datetime.now(timezone.utc)
    period_start = _current_period_start_utc(period, cur)
    if period_start is None:
        return False
    anchor = rec.budget_reset_at or rec.created_at
    if anchor is None:
        res = await db.execute(
            update(model_cls)
            .where(model_cls.id == rec.id, model_cls.budget_reset_at.is_(None))
            .values(budget_reset_at=cur)
            .execution_options(synchronize_session=False)
        )
        await db.commit()
        if (res.rowcount or 0) > 0:
            rec.budget_reset_at = cur
            return True
        return False
    if anchor.tzinfo is None:
        anchor = anchor.replace(tzinfo=timezone.utc)
    else:
        anchor = anchor.astimezone(timezone.utc)
    if anchor >= period_start:
        return False
    # Conditional UPDATE ensures at most ONE concurrent request resets used_cny to 0.0 per period.
    # NOTE: VirtualKey.reserved_cny is intentionally NOT cleared here because unsettled async tasks
    # still hold budget reservations until they reach a terminal state.
    res = await db.execute(
        update(model_cls)
        .where(
            model_cls.id == rec.id,
            or_(model_cls.budget_reset_at.is_(None), model_cls.budget_reset_at < period_start),
        )
        .values(used_cny=0.0, budget_reset_at=cur)
        .execution_options(synchronize_session=False)
    )
    await db.commit()
    if (res.rowcount or 0) > 0:
        rec.used_cny = 0.0
        rec.budget_reset_at = cur
        return True
    # Another concurrent request won the reset race; refresh to pick up latest used_cny
    await db.refresh(rec)
    return False


def maybe_reset_periodic_budget(key_rec: VirtualKey, now: datetime | None = None) -> bool:
    """Auto-reset used_cny when crossing a business-timezone day ('daily') or month ('monthly') boundary."""
    period = (getattr(key_rec, "budget_period", None) or "total").strip().lower()
    if period not in {"daily", "monthly"}:
        return False
    cur = now or datetime.now(timezone.utc)
    if cur.tzinfo is None:
        cur = cur.replace(tzinfo=timezone.utc)
    else:
        cur = cur.astimezone(timezone.utc)
    anchor = key_rec.budget_reset_at or key_rec.created_at
    if anchor is None:
        key_rec.budget_reset_at = cur
        return True
    if anchor.tzinfo is None:
        anchor = anchor.replace(tzinfo=timezone.utc)
    else:
        anchor = anchor.astimezone(timezone.utc)
    biz_tz = timezone(timedelta(hours=float(settings.omnigate_timezone_offset_hours)))
    cur_local = cur.astimezone(biz_tz)
    anchor_local = anchor.astimezone(biz_tz)
    should_reset = (
        (period == "daily" and anchor_local.date() < cur_local.date())
        or (period == "monthly" and (anchor_local.year, anchor_local.month) < (cur_local.year, cur_local.month))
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
    stage = "auth_quota"
    kernel_invariant = True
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
        # department -> {request_id: reserved_cny}
        self._dept_inflight: dict[str, dict[str, float]] = {}

    def reset_reservations(self) -> None:
        self._inflight.clear()
        self._dept_inflight.clear()

    def get_inflight_reserved(self, app_id: int) -> float:
        return sum(self._inflight.get(app_id, {}).values())

    def get_dept_inflight_reserved(self, dept_name: str) -> float:
        return sum(self._dept_inflight.get(dept_name, {}).values())

    def _release_reservation(self, ctx: PluginContext) -> None:
        key_id = ctx.extra_params.get("_reserved_key_id")
        if key_id is None and ctx.key_record is not None:
            try:
                from sqlalchemy import inspect as _sa_inspect

                ident = _sa_inspect(ctx.key_record).identity
                if ident:
                    key_id = ident[0]
                else:
                    key_id = ctx.key_record.id
            except Exception:
                key_id = None
        if key_id is not None and ctx.concurrency_acquired:
            concurrency_limiter.release(int(key_id), ctx.request_id)
            ctx.concurrency_acquired = False
        if key_id is None:
            return
        dept_name = str(ctx.extra_params.get("_reserved_dept") or "").strip()
        if not dept_name and ctx.key_record is not None:
            try:
                dept_name = (getattr(ctx.key_record, "department", "") or "").strip()
            except Exception:
                dept_name = ""
        if dept_name:
            dept_bucket = self._dept_inflight.get(dept_name)
            if dept_bucket:
                dept_bucket.pop(ctx.request_id, None)
                if not dept_bucket:
                    self._dept_inflight.pop(dept_name, None)
        if ctx.reserved_budget_cny <= 0:
            return
        bucket = self._inflight.get(int(key_id))
        if bucket:
            bucket.pop(ctx.request_id, None)
            if not bucket:
                self._inflight.pop(int(key_id), None)
        ctx.reserved_budget_cny = 0.0

    def release_for_ctx(self, ctx: PluginContext) -> None:
        key_id = ctx.extra_params.get("_reserved_key_id")
        dept_name = str(ctx.extra_params.get("_reserved_dept") or "").strip()
        had_dist_conc = bool(ctx.extra_params.pop("_dist_concurrency_acquired", False))
        had_dist_app_bud = bool(ctx.extra_params.pop("_dist_app_budget_reserved", False))
        had_dist_dept_bud = bool(ctx.extra_params.pop("_dist_dept_budget_reserved", False))
        self._release_reservation(ctx)
        if had_dist_conc or had_dist_app_bud or had_dist_dept_bud:
            import asyncio
            from app.core.cluster import cluster_manager

            async def _cleanup_dist() -> None:
                if had_dist_conc and key_id is not None:
                    await concurrency_limiter.release_async(int(key_id), ctx.request_id)
                if had_dist_app_bud and key_id is not None:
                    try:
                        await cluster_manager.release_budget_amount(f"app:{int(key_id)}", ctx.request_id)
                    except Exception:
                        pass
                if had_dist_dept_bud and dept_name:
                    try:
                        await cluster_manager.release_budget_amount(f"dept:{dept_name}", ctx.request_id)
                    except Exception:
                        pass

            try:
                asyncio.get_running_loop().create_task(_cleanup_dist())
            except RuntimeError:
                pass

    async def _release_reservation_async(self, ctx: PluginContext) -> None:
        key_id = ctx.extra_params.get("_reserved_key_id")
        dept_name = str(ctx.extra_params.get("_reserved_dept") or "").strip()
        had_dist_conc = bool(ctx.extra_params.pop("_dist_concurrency_acquired", False))
        had_dist_app_bud = bool(ctx.extra_params.pop("_dist_app_budget_reserved", False))
        had_dist_dept_bud = bool(ctx.extra_params.pop("_dist_dept_budget_reserved", False))
        self._release_reservation(ctx)
        if had_dist_conc or had_dist_app_bud or had_dist_dept_bud:
            from app.core.cluster import cluster_manager

            if had_dist_conc and key_id is not None:
                await concurrency_limiter.release_async(int(key_id), ctx.request_id)
            if had_dist_app_bud and key_id is not None:
                try:
                    await cluster_manager.release_budget_amount(f"app:{int(key_id)}", ctx.request_id)
                except Exception:
                    pass
            if had_dist_dept_bud and dept_name:
                try:
                    await cluster_manager.release_budget_amount(f"dept:{dept_name}", ctx.request_id)
                except Exception:
                    pass

    async def before_request(self, ctx: PluginContext, config: dict[str, Any]) -> str | None:
        if not ctx.api_key:
            raise PluginBlockError(401, "missing_api_key", "缺少 Authorization Bearer 虚拟 API Key", self.name)

        if ctx.db is None:
            raise PluginBlockError(500, "db_unavailable", "数据库会话不可用", self.name)

        raw_key = ctx.api_key.strip()
        if raw_key.startswith("sha256:") and not getattr(ctx, "internal_trusted", False):
            raise PluginBlockError(401, "invalid_api_key", "无效的应用 App Key", self.name)
        key_h = raw_key.split(":", 1)[1] if raw_key.startswith("sha256:") else hash_app_key(raw_key)
        result = await ctx.db.execute(
            select(VirtualKey)
            .options(selectinload(VirtualKey.model_grants))
            .where(
                or_(
                    VirtualKey.key_hash == key_h,
                    VirtualKey.secondary_key_hash == key_h,
                    VirtualKey.key_value == raw_key,
                    VirtualKey.key_value == f"sha256:{key_h}",
                )
            )
        )
        key_rec = result.scalar_one_or_none()
        if key_rec is None:
            raise PluginBlockError(401, "invalid_api_key", "无效的应用 App Key", self.name)

        # R1: Dual-key smooth rotation grace-period verification
        used_grace_key = False
        is_primary_match = (
            (key_rec.key_hash and key_rec.key_hash == key_h)
            or key_rec.key_value == raw_key
            or key_rec.key_value == f"sha256:{key_h}"
        )
        if not is_primary_match and getattr(key_rec, "secondary_key_hash", "") == key_h:
            sec_exp = getattr(key_rec, "secondary_key_expires_at", None)
            now_utc = datetime.now(timezone.utc)
            if sec_exp is None:
                raise PluginBlockError(401, "secondary_key_expired", "旧 App Key 已失效，请切换至新 Key", self.name)
            if sec_exp.tzinfo is None:
                sec_exp = sec_exp.replace(tzinfo=timezone.utc)
            if sec_exp <= now_utc:
                raise PluginBlockError(401, "secondary_key_expired", "旧 App Key 宽限期已过，请切换至新 Key", self.name)
            used_grace_key = True
            ctx.add_tag("grace_key")
            ctx.extra_params["_used_grace_key"] = True
            # Normalize to canonical stored key so per-app rate limits and plugin overrides stay unified
            ctx.api_key = key_rec.key_value
            ctx._cached_active_plugins = None

        if config.get("reject_disabled_key", True) and not key_rec.active:
            raise PluginBlockError(401, "key_disabled", f"应用「{key_rec.name}」已被禁用", self.name)

        ctx.extra_params["_reserved_key_id"] = int(key_rec.id)
        ctx.extra_params["_reserved_dept"] = (getattr(key_rec, "department", "") or "").strip()

        # Expiration check (#6)
        if key_rec.expires_at is not None:
            exp = key_rec.expires_at
            if exp.tzinfo is None:
                exp = exp.replace(tzinfo=timezone.utc)
            if exp <= datetime.now(timezone.utc):
                raise PluginBlockError(401, "app_key_expired", f"应用「{key_rec.name}」的 App Key 已过期", self.name)

        # IP / CIDR whitelist check (#6) — fail closed whenever whitelist is configured
        is_shadow = bool(ctx.extra_params.get("_is_shadow"))
        is_internal_bg = is_shadow or bool(ctx.extra_params.get("_is_batch"))
        if (key_rec.ip_whitelist or "").strip() and not is_internal_bg:
            if not _is_ip_allowed(ctx.client_ip, key_rec.ip_whitelist):
                raise PluginBlockError(
                    403,
                    "ip_not_allowed",
                    f"来源 IP ({ctx.client_ip or 'unknown'}) 不在应用「{key_rec.name}」的访问白名单内",
                    self.name,
                )

        if not is_shadow:
            await _atomic_reset_periodic_budget(ctx.db, VirtualKey, key_rec)

        grants = list(key_rec.model_grants or [])
        matched_grant = next((g for g in grants if g.model_name == ctx.logical_model), None)
        access_mode = (getattr(key_rec, "model_access_mode", None) or "all").strip().lower()
        allowed_legacy = [m.strip() for m in (key_rec.allowed_models or "*").split(",") if m.strip()]
        enabled_grants = {g.model_name for g in grants if g.enabled}

        def _is_model_permitted(model_name: str) -> bool:
            if access_mode == "restricted":
                return model_name in enabled_grants
            if allowed_legacy and "*" not in allowed_legacy:
                return model_name in allowed_legacy or model_name in enabled_grants
            return True

        if config.get("enforce_model_whitelist", True) and not is_shadow:
            if not _is_model_permitted(ctx.logical_model):
                # Allow smart_router virtual trigger_model (e.g. 'auto-route') when active and at least one
                # target model (simple_model / complex_model) is authorized for this app.
                from app.core.plugin_engine import plugin_manager as _pm

                sr_active = next(
                    (r for r in _pm.resolve_active(ctx.api_key, phase="pre") if r.plugin.name == "smart_router"),
                    None,
                )
                sr_trigger = str((sr_active.config if sr_active else {}).get("trigger_model") or "auto-route").strip()
                sr_targets = [
                    str((sr_active.config if sr_active else {}).get("simple_model") or "chat-fast").strip(),
                    str((sr_active.config if sr_active else {}).get("complex_model") or "chat-smart").strip(),
                ]
                if not (
                    sr_active is not None
                    and sr_trigger
                    and ctx.logical_model == sr_trigger
                    and any(t and _is_model_permitted(t) for t in sr_targets)
                ):
                    raise PluginBlockError(
                        403,
                        "model_not_allowed",
                        f"应用「{key_rec.name}」未获得模型「{ctx.logical_model}」的访问授权",
                        self.name,
                    )

        # Bind key_record early so _release_reservation() can always clean up concurrency &
        # in-flight budget reservations if any subsequent check (e.g. department budget) raises.
        ctx.key_record = key_rec

        # B7: Validate app vs request-header allowed_regions intersection early BEFORE caches (prio 40/42)
        app_reg_raw = (getattr(key_rec, "allowed_regions", "") or "").strip()
        req_reg_raw = str(ctx.extra_params.get("_allowed_regions") or "").strip()
        if app_reg_raw and req_reg_raw:
            app_rset = {r.strip().lower() for r in app_reg_raw.replace(";", ",").split(",") if r.strip() and r.strip() != "*"}
            req_rset = {r.strip().lower() for r in req_reg_raw.replace(";", ",").split(",") if r.strip() and r.strip() != "*"}
            if app_rset and req_rset and not (app_rset & req_rset):
                raise PluginBlockError(
                    403,
                    "region_compliance_blocked",
                    "数据出境合规拦截：请求头要求的区域与当前应用允许的区域白名单无交集",
                    self.name,
                )

        # Shadow mirror traffic is non-blocking evaluation traffic: never consume production
        # concurrency slots or in-flight budget reservations.
        max_conc = int(getattr(key_rec, "max_concurrency", 0) or 0)
        cur_conc = 0
        db_reserved = max(0.0, float(getattr(key_rec, "reserved_cny", 0.0) or 0.0))
        remaining = key_rec.budget_cny - key_rec.used_cny - db_reserved
        downgrade_note = ""
        dept_pool: DepartmentBudget | None = None
        if not is_shadow:
            from app.core.cluster import cluster_manager

            # In-flight concurrency protection (#2) — automatically uses distributed backend when enabled
            if cluster_manager.is_distributed:
                ok_conc, cur_conc = await concurrency_limiter.acquire_async(key_rec.id, ctx.request_id, max_conc)
                if ok_conc:
                    ctx.extra_params["_dist_concurrency_acquired"] = True
            else:
                ok_conc, cur_conc = concurrency_limiter.acquire(key_rec.id, ctx.request_id, max_conc)
            if not ok_conc:
                raise PluginBlockError(
                    429,
                    "concurrency_limit_exceeded",
                    f"应用「{key_rec.name}」并发请求数已达上限（在途 {cur_conc} / 上限 {max_conc}），请稍后重试",
                    self.name,
                )
            ctx.concurrency_acquired = True
            ctx.extra_params["_reserved_key_id"] = key_rec.id

            if cluster_manager.is_distributed:
                try:
                    inflight = await cluster_manager.get_reserved_budget(f"app:{key_rec.id}")
                except Exception:
                    inflight = self.get_inflight_reserved(key_rec.id)
            else:
                inflight = self.get_inflight_reserved(key_rec.id)
            remaining = key_rec.budget_cny - key_rec.used_cny - db_reserved - inflight
            if config.get("check_budget", True):
                if remaining <= 0:
                    await self._release_reservation_async(ctx)
                    reserve_hint = f" + 异步预冻结 ¥{db_reserved:.4f}" if db_reserved > 0 else ""
                    raise PluginBlockError(
                        402,
                        "budget_exceeded",
                        f"应用「{key_rec.name}」预算已耗尽或已被并发在途请求占满（已用 ¥{key_rec.used_cny:.4f}{reserve_hint} + 在途 ¥{inflight:.4f} / 上限 ¥{key_rec.budget_cny:.2f}）",
                        self.name,
                    )
                min_reserve = max(0.0, float(config.get("min_reserve_cny", 0.0005) or 0.0))
                if min_reserve > 0:
                    reserve_amt = min(remaining, min_reserve)
                    if cluster_manager.is_distributed:
                        ok_res, cur_res = await cluster_manager.reserve_budget_amount(
                            f"app:{key_rec.id}",
                            ctx.request_id,
                            amount=reserve_amt,
                            available_limit=max(0.0, key_rec.budget_cny - key_rec.used_cny - db_reserved),
                        )
                        if not ok_res:
                            await self._release_reservation_async(ctx)
                            raise PluginBlockError(
                                402,
                                "budget_exceeded",
                                f"应用「{key_rec.name}」预算已被集群并发在途请求占满（已用 ¥{key_rec.used_cny:.4f} + 异步预冻结 ¥{db_reserved:.4f} + 在途 ¥{cur_res:.4f} / 上限 ¥{key_rec.budget_cny:.2f}）",
                                self.name,
                            )
                        ctx.extra_params["_dist_app_budget_reserved"] = True
                    else:
                        self._inflight.setdefault(key_rec.id, {})[ctx.request_id] = reserve_amt
                    ctx.reserved_budget_cny = reserve_amt

                # Department-level shared hard budget pool check (#5)
                dept_name = (getattr(key_rec, "department", "") or "").strip()
                if dept_name:
                    ctx.extra_params["_reserved_dept"] = dept_name
                    dept_pool = (
                        await ctx.db.execute(
                            select(DepartmentBudget).where(
                                DepartmentBudget.department == dept_name,
                                DepartmentBudget.enabled.is_(True),
                            )
                        )
                    ).scalar_one_or_none()
                    if dept_pool is not None:
                        await _atomic_reset_periodic_budget(ctx.db, DepartmentBudget, dept_pool)
                        if cluster_manager.is_distributed:
                            try:
                                dept_inflight = await cluster_manager.get_reserved_budget(f"dept:{dept_name}")
                            except Exception:
                                dept_inflight = self.get_dept_inflight_reserved(dept_name)
                        else:
                            dept_inflight = self.get_dept_inflight_reserved(dept_name)
                        dept_remaining = dept_pool.budget_cny - dept_pool.used_cny - dept_inflight
                        if dept_pool.budget_cny > 0 and dept_remaining <= 0:
                            await self._release_reservation_async(ctx)
                            raise PluginBlockError(
                                402,
                                "department_budget_exceeded",
                                f"部门「{dept_name}」共享预算池已耗尽（已用 ¥{dept_pool.used_cny:.4f} + 在途 ¥{dept_inflight:.4f} / 上限 ¥{dept_pool.budget_cny:.2f}）",
                                self.name,
                            )
                        if dept_pool.budget_cny > 0 and min_reserve > 0:
                            dept_reserve = min(dept_remaining, min_reserve)
                            if cluster_manager.is_distributed:
                                ok_d, cur_d = await cluster_manager.reserve_budget_amount(
                                    f"dept:{dept_name}",
                                    ctx.request_id,
                                    amount=dept_reserve,
                                    available_limit=max(0.0, dept_pool.budget_cny - dept_pool.used_cny),
                                )
                                if not ok_d:
                                    await self._release_reservation_async(ctx)
                                    raise PluginBlockError(
                                        402,
                                        "department_budget_exceeded",
                                        f"部门「{dept_name}」共享预算池已被集群在途请求占满（已用 ¥{dept_pool.used_cny:.4f} + 在途 ¥{cur_d:.4f} / 上限 ¥{dept_pool.budget_cny:.2f}）",
                                        self.name,
                                    )
                                ctx.extra_params["_dist_dept_budget_reserved"] = True
                            else:
                                self._dept_inflight.setdefault(dept_name, {})[ctx.request_id] = dept_reserve

                # R9 / B9: Budget soft-cap auto-downgrade (skip non-chat embeddings endpoints)
                if "embeddings" not in ctx.tags and not ctx.extra_params.get("_skip_downgrade"):
                    app_soft_pct = int(getattr(key_rec, "soft_budget_pct", 0) or 0)
                    app_dg_model = (getattr(key_rec, "downgrade_model", "") or "").strip()
                    app_usage_pct = ((key_rec.used_cny / key_rec.budget_cny) * 100.0) if key_rec.budget_cny > 0 else 0.0
                    dg_target = ""
                    dg_reason = ""
                    if app_soft_pct > 0 and app_dg_model and app_usage_pct >= app_soft_pct:
                        dg_target = app_dg_model
                        dg_reason = f"应用预算达 {app_usage_pct:.1f}%≥{app_soft_pct}%"
                    elif dept_pool is not None and dept_pool.budget_cny > 0:
                        d_soft_pct = int(getattr(dept_pool, "soft_budget_pct", 0) or 0)
                        d_dg_model = (getattr(dept_pool, "downgrade_model", "") or "").strip()
                        d_usage_pct = (dept_pool.used_cny / dept_pool.budget_cny) * 100.0
                        if d_soft_pct > 0 and d_dg_model and d_usage_pct >= d_soft_pct:
                            dg_target = d_dg_model
                            dg_reason = f"部门预算达 {d_usage_pct:.1f}%≥{d_soft_pct}%"

                    if dg_target and dg_target != ctx.logical_model and (
                        not config.get("enforce_model_whitelist", True) or _is_model_permitted(dg_target)
                    ):
                        orig_m = ctx.logical_model
                        ctx.logical_model = dg_target
                        matched_grant = next((g for g in grants if g.model_name == dg_target), None)
                        ctx.add_tag("budget_downgrade")
                        downgrade_note = f" · 触发软上限降级({dg_reason}：{orig_m}→{dg_target})"

        ctx.model_grant = matched_grant if (matched_grant and matched_grant.enabled) else None
        grant_note = " · 含专属限流" if (
            ctx.model_grant
            and (ctx.model_grant.rpm_limit_override is not None or ctx.model_grant.tpm_limit_override is not None)
        ) else ""
        conc_note = f" · 并发 {cur_conc}/{max_conc}" if max_conc > 0 else ""
        grace_note = " · 宽限期旧Key" if used_grace_key else ""
        return f"鉴权通过：{key_rec.name}（可用预算 ¥{max(0.0, remaining):.2f}{grant_note}{conc_note}{grace_note}{downgrade_note}）"

    async def after_response(self, ctx: PluginContext, config: dict[str, Any]) -> str | None:
        await self._release_reservation_async(ctx)
        return None

    async def on_error(self, ctx: PluginContext, error: Exception, config: dict[str, Any]) -> str | None:
        await self._release_reservation_async(ctx)
        return None
