from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.db.models import AuditLog, ProviderInvoiceRecord


def _parse_day_bounds(period_start: str, period_end: str) -> tuple[datetime, datetime]:
    ps = (period_start or "").strip()
    pe = (period_end or "").strip()
    if len(ps) != 10 or len(pe) != 10:
        raise ValueError("日期必须为严格的 YYYY-MM-DD 格式")
    local_tz = timezone(timedelta(hours=int(settings.omnigate_timezone_offset_hours)))
    s_local = datetime.strptime(ps, "%Y-%m-%d").replace(tzinfo=local_tz)
    e_local = datetime.strptime(pe, "%Y-%m-%d").replace(tzinfo=local_tz) + timedelta(days=1)
    if s_local >= e_local:
        raise ValueError("period_start 不能晚于 period_end")
    return s_local.astimezone(timezone.utc), e_local.astimezone(timezone.utc)


async def preview_provider_reconciliation(
    db: AsyncSession,
    *,
    provider_name: str,
    period_start: str,
    period_end: str,
    official_cost_cny: float,
) -> dict[str, Any]:
    start_dt, end_dt = _parse_day_bounds(period_start, period_end)
    from sqlalchemy import or_

    where_clause = [
        AuditLog.provider_name == provider_name,
        AuditLog.created_at >= start_dt,
        AuditLog.created_at < end_dt,
        or_(AuditLog.status_code == 200, AuditLog.cost_cny > 0, AuditLog.free_tokens_consumed > 0),
    ]
    agg = (
        await db.execute(
            select(
                func.count(AuditLog.id),
                func.coalesce(func.sum(AuditLog.prompt_tokens), 0),
                func.coalesce(func.sum(AuditLog.completion_tokens), 0),
                func.coalesce(func.sum(AuditLog.cached_tokens), 0),
                func.coalesce(func.sum(AuditLog.free_tokens_consumed), 0),
                func.coalesce(func.sum(AuditLog.cost_cny), 0.0),
            ).where(*where_clause)
        )
    ).one()

    reqs = int(agg[0] or 0)
    p_tok = int(agg[1] or 0)
    c_tok = int(agg[2] or 0)
    cached_tok = int(agg[3] or 0)
    free_tok = int(agg[4] or 0)
    gw_cost = float(agg[5] or 0.0)
    off_cost = float(official_cost_cny or 0.0)
    diff_cny = round(gw_cost - off_cost, 6)
    if off_cost > 0:
        diff_pct = round((abs(diff_cny) / off_cost) * 100.0, 2)
    else:
        diff_pct = 100.0 if gw_cost > 0 else 0.0

    # Per-model breakdown to pinpoint pricing drift
    by_model_rows = (
        await db.execute(
            select(
                AuditLog.logical_model,
                func.count(AuditLog.id),
                func.coalesce(func.sum(AuditLog.prompt_tokens + AuditLog.completion_tokens), 0),
                func.coalesce(func.sum(AuditLog.cached_tokens), 0),
                func.coalesce(func.sum(AuditLog.cost_cny), 0.0),
            )
            .where(*where_clause)
            .group_by(AuditLog.logical_model)
            .order_by(func.sum(AuditLog.cost_cny).desc())
        )
    ).all()
    by_model = [
        {
            "logical_model": r[0],
            "requests": int(r[1] or 0),
            "tokens": int(r[2] or 0),
            "cached_tokens": int(r[3] or 0),
            "gateway_cost_cny": round(float(r[4] or 0.0), 6),
        }
        for r in by_model_rows
    ]

    # Automated root-cause hints
    hints: list[str] = []
    if reqs == 0 and off_cost > 0:
        hints.append("该时间窗内网关无成功审计记录，请核对是否存在绕过网关的直连调用或时间区间偏移。")
    elif diff_pct <= 2.0:
        hints.append("网关计费与官方账单高度吻合（偏差 ≤ 2%），单价与折扣配置准确。")
    elif diff_cny > 0:
        hints.append("网关估算高于官方实付：常见原因包括官方赠送免费额度、Prompt 缓存命中折扣或夜间低谷折扣尚未同步配置。")
        if cached_tok == 0:
            hints.append("本周期未记录到 cached_tokens，建议核查上游是否返回 prompt_tokens_details.cached_tokens。")
    else:
        hints.append("网关估算低于官方实付：建议核查模型输入/输出单价、推理 Token 计费或非网关通道的额外调用。")
    if free_tok > 0:
        hints.append(f"周期内网关抵扣免费额度 {free_tok:,} tokens，请确认与官方免费赠送额度一致。")

    return {
        "provider_name": provider_name,
        "period_start": period_start.strip(),
        "period_end": period_end.strip(),
        "official_cost_cny": round(off_cost, 6),
        "gateway_cost_cny": round(gw_cost, 6),
        "diff_cny": diff_cny,
        "diff_pct": diff_pct,
        "gateway_requests": reqs,
        "gateway_tokens": p_tok + c_tok,
        "cached_tokens": cached_tok,
        "free_tokens_consumed": free_tok,
        "diagnosis": " ".join(hints),
        "by_model": by_model,
    }


def serialize_invoice(rec: ProviderInvoiceRecord) -> dict[str, Any]:
    return {
        "id": rec.id,
        "provider_name": rec.provider_name,
        "period_start": rec.period_start,
        "period_end": rec.period_end,
        "official_cost_cny": rec.official_cost_cny,
        "gateway_cost_cny": rec.gateway_cost_cny,
        "diff_cny": rec.diff_cny,
        "diff_pct": rec.diff_pct,
        "gateway_requests": rec.gateway_requests,
        "gateway_tokens": rec.gateway_tokens,
        "diagnosis": rec.diagnosis,
        "note": rec.note,
        "created_by": rec.created_by,
        "created_at": rec.created_at.isoformat() if rec.created_at else None,
    }
