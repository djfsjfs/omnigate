from __future__ import annotations

from datetime import datetime, timedelta, timezone
import html
from typing import Any

from sqlalchemy import func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.core.sunset_notifier import send_email_via_smtp
from app.db.models import AdminUser, AuditLog, DepartmentBudget, InAppNotification, Role


def _business_tz() -> timezone:
    return timezone(timedelta(hours=int(settings.omnigate_timezone_offset_hours)))


def maybe_reset_department_budget(db_rec: DepartmentBudget, now: datetime | None = None) -> bool:
    period = (db_rec.budget_period or "monthly").strip().lower()
    if period not in {"daily", "monthly"}:
        return False
    tz = _business_tz()
    cur = now or datetime.now(timezone.utc)
    if cur.tzinfo is None:
        cur = cur.replace(tzinfo=timezone.utc)
    anchor = db_rec.budget_reset_at or db_rec.created_at
    if anchor is None:
        db_rec.budget_reset_at = cur
        return True
    if anchor.tzinfo is None:
        anchor = anchor.replace(tzinfo=timezone.utc)
    cur_local = cur.astimezone(tz)
    anchor_local = anchor.astimezone(tz)
    should_reset = (
        (period == "daily" and anchor_local.date() < cur_local.date())
        or (period == "monthly" and (anchor_local.year, anchor_local.month) < (cur_local.year, cur_local.month))
    )
    if should_reset:
        db_rec.used_cny = 0.0
        db_rec.budget_reset_at = cur
        return True
    return False


async def deduct_department_budget(db: AsyncSession, department: str, cost_cny: float) -> None:
    if not department or cost_cny <= 0:
        return
    await db.execute(
        update(DepartmentBudget)
        .where(DepartmentBudget.department == department, DepartmentBudget.enabled.is_(True))
        .values(used_cny=DepartmentBudget.used_cny + cost_cny)
        .execution_options(synchronize_session=False)
    )


async def build_department_finops_summary(
    db: AsyncSession,
    dept_budget: DepartmentBudget,
    *,
    days: int = 7,
) -> dict[str, Any]:
    since = datetime.now(timezone.utc) - timedelta(days=max(1, days))
    row = (
        await db.execute(
            select(
                func.count(AuditLog.id),
                func.coalesce(func.sum(AuditLog.prompt_tokens), 0),
                func.coalesce(func.sum(AuditLog.completion_tokens), 0),
                func.coalesce(func.sum(AuditLog.cost_cny), 0.0),
            ).where(
                AuditLog.department == dept_budget.department,
                AuditLog.created_at >= since,
                or_(AuditLog.status_code < 400, AuditLog.cost_cny > 0, AuditLog.free_tokens_consumed > 0),
                ~func.coalesce(AuditLog.tags, "").contains("shadow"),
            )
        )
    ).one()
    reqs = int(row[0] or 0)
    p_tok = int(row[1] or 0)
    c_tok = int(row[2] or 0)
    period_cost = float(row[3] or 0.0)

    daily_burn = period_cost / max(1, days)
    remaining = max(0.0, float(dept_budget.budget_cny or 0.0) - float(dept_budget.used_cny or 0.0))
    projected_days_left = round(remaining / daily_burn, 1) if daily_burn > 1e-9 else None
    usage_pct = round((dept_budget.used_cny / dept_budget.budget_cny) * 100, 1) if dept_budget.budget_cny > 0 else 0.0

    return {
        "id": dept_budget.id,
        "department": dept_budget.department,
        "budget_cny": dept_budget.budget_cny,
        "used_cny": round(dept_budget.used_cny, 6),
        "soft_budget_pct": int(getattr(dept_budget, "soft_budget_pct", 0) or 0),
        "downgrade_model": (getattr(dept_budget, "downgrade_model", "") or "").strip(),
        "remaining_cny": round(remaining, 6),
        "usage_pct": usage_pct,
        "budget_period": dept_budget.budget_period,
        "owner_email": dept_budget.owner_email,
        "report_schedule": dept_budget.report_schedule,
        "enabled": dept_budget.enabled,
        "last_report_sent_at": dept_budget.last_report_sent_at.isoformat() if dept_budget.last_report_sent_at else None,
        "window_days": days,
        "window_requests": reqs,
        "window_tokens": p_tok + c_tok,
        "window_cost_cny": round(period_cost, 6),
        "daily_burn_cny": round(daily_burn, 6),
        "projected_days_left": projected_days_left,
    }


async def _global_admin_usernames(db: AsyncSession) -> list[str]:
    global_roles = {
        r.code
        for r in (await db.execute(select(Role).where(Role.data_scope == "all"))).scalars().all()
    } | {"super_admin", "admin"}
    users = (
        await db.execute(select(AdminUser.username).where(AdminUser.active.is_(True), AdminUser.role.in_(global_roles)))
    ).scalars().all()
    names = sorted({str(u).strip() for u in users if u and str(u).strip()} | {settings.omnigate_admin_user})
    return names


_FINOPS_RETRY_BACKOFF: dict[int, tuple[int, float]] = {}  # dept_id -> (attempts, next_retry_mono)
_FINOPS_BACKOFF_SECS = (300.0, 900.0, 3600.0, 21600.0)


async def send_department_finops_report(
    db: AsyncSession,
    dept_budget: DepartmentBudget,
    *,
    days: int = 7,
    reset_after_summary: bool = False,
) -> dict[str, Any]:
    from app.plugins.auth_quota import _atomic_reset_periodic_budget

    if not reset_after_summary and await _atomic_reset_periodic_budget(db, DepartmentBudget, dept_budget):
        await db.flush()
    summary = await build_department_finops_summary(db, dept_budget, days=days)
    forecast_txt = (
        f"按近 {days} 天日均消费 ¥{summary['daily_burn_cny']:.4f} 预测，剩余预算预计可用 {summary['projected_days_left']} 天"
        if summary["projected_days_left"] is not None
        else f"近 {days} 天暂无显著消费消耗"
    )
    title = f"FinOps 部门成本报表：「{dept_budget.department}」本期已用 {summary['usage_pct']}%"
    plain = (
        f"部门：{dept_budget.department}\n"
        f"本期预算：¥{summary['used_cny']:.4f} / ¥{summary['budget_cny']:.2f}（{summary['usage_pct']}%，周期：{summary['budget_period']}）\n"
        f"近 {days} 天统计：{summary['window_requests']} 次调用 · {summary['window_tokens']:,} tokens · 消费 ¥{summary['window_cost_cny']:.4f}\n"
        f"预算趋势预测：{forecast_txt}\n"
        f"—— OmniGate FinOps 成本治理中心"
    )
    html_body = f"""
    <div style="font-family: -apple-system, BlinkMacSystemFont, 'PingFang SC', sans-serif; max-width: 580px; margin: 0 auto; border: 1px solid #e2e8f0; border-radius: 12px; overflow: hidden;">
      <div style="background: #4f46e5; color: #fff; padding: 14px 20px; font-weight: 600; font-size: 15px;">{html.escape(title)}</div>
      <div style="padding: 18px 20px; color: #0f172a; font-size: 13px; line-height: 1.7;">
        <p><strong>本期预算池：</strong>¥{summary['used_cny']:.4f} / ¥{summary['budget_cny']:.2f}（{summary['usage_pct']}% · 周期 {html.escape(str(summary['budget_period']))}）</p>
        <p><strong>近 {days} 天消耗：</strong>{summary['window_requests']} 次请求 · {summary['window_tokens']:,} Tokens · ¥{summary['window_cost_cny']:.4f}</p>
        <p><strong>预算耗尽预测：</strong>{html.escape(forecast_txt)}</p>
      </div>
    </div>
    """

    recipients = [e.strip() for e in (dept_budget.owner_email or "").replace(";", ",").split(",") if e.strip()]
    email_ok, email_detail = await send_email_via_smtp(db, recipients, subject=f"[OmniGate FinOps] {title}", text_body=plain, html_body=html_body)
    smtp_skipped = (
        ("未配置或未启用" in email_detail)
        or ("未开启" in email_detail)
        or ("未找到有效收件人邮箱" in email_detail)
    )
    # Scope in-app department cost reports to global-scope admins (not broadcast '*' to unrelated departments)
    # Stamp last_report_sent_at when in-app succeeded and SMTP is unconfigured/no valid recipients or succeeded so scheduler never spams every 60s.
    should_stamp = email_ok or not recipients or smtp_skipped
    if should_stamp:
        if reset_after_summary:
            await _atomic_reset_periodic_budget(db, DepartmentBudget, dept_budget)
        for admin_uname in await _global_admin_usernames(db):
            db.add(
                InAppNotification(
                    title=title,
                    content=plain,
                    level="warning" if summary["usage_pct"] >= 80 else "info",
                    category="finops_report",
                    related_model="",
                    recipient_username=admin_uname,
                )
            )
        dept_budget.last_report_sent_at = datetime.now(timezone.utc)
        _FINOPS_RETRY_BACKOFF.pop(dept_budget.id, None)
    await db.commit()
    return {"ok": should_stamp, "summary": summary, "email_sent": email_ok, "email_detail": email_detail, "recipients": recipients}


async def check_and_dispatch_finops_reports(
    db: AsyncSession,
    *,
    now: datetime | None = None,
) -> int:
    """Periodic sweep for scheduled weekly/monthly department FinOps reports."""
    import time as _time

    cur = now or datetime.now(timezone.utc)
    if cur.tzinfo is None:
        cur = cur.replace(tzinfo=timezone.utc)
    tz = _business_tz()
    cur_local = cur.astimezone(tz)
    rows = (
        await db.execute(
            select(DepartmentBudget).where(
                DepartmentBudget.enabled.is_(True),
                DepartmentBudget.report_schedule.in_(["weekly", "monthly"]),
            )
        )
    ).scalars().all()
    dispatched = 0
    now_mono = _time.monotonic()
    for rec in rows:
        if now is None:
            retry_info = _FINOPS_RETRY_BACKOFF.get(rec.id)
            if retry_info is not None and now_mono < retry_info[1]:
                continue
        sched = (rec.report_schedule or "none").strip().lower()
        last_sent = rec.last_report_sent_at
        if last_sent is not None:
            if last_sent.tzinfo is None:
                last_sent = last_sent.replace(tzinfo=timezone.utc)
            last_local = last_sent.astimezone(tz)
            if sched == "weekly" and (cur - last_sent) < timedelta(days=7):
                continue
            if sched == "monthly" and (last_local.year, last_local.month) >= (cur_local.year, cur_local.month):
                continue
        else:
            # First run: wait until at least 1 day after creation so newly created pools don't immediately spam
            created = rec.created_at
            if created is not None:
                if created.tzinfo is None:
                    created = created.replace(tzinfo=timezone.utc)
                if (cur - created) < timedelta(days=1):
                    continue
        days = 30 if sched == "monthly" else 7
        res = await send_department_finops_report(db, rec, days=days, reset_after_summary=True)
        if res.get("ok"):
            dispatched += 1
        elif now is None:
            attempts = (_FINOPS_RETRY_BACKOFF.get(rec.id, (0, 0.0))[0]) + 1
            delay = _FINOPS_BACKOFF_SECS[min(attempts - 1, len(_FINOPS_BACKOFF_SECS) - 1)]
            _FINOPS_RETRY_BACKOFF[rec.id] = (attempts, now_mono + delay)
    return dispatched
