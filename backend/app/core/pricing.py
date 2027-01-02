from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, time as dt_time, timedelta, timezone
from typing import Any

from app.config import settings
from app.core.billing_rules import evaluate_billing_rule, parse_billing_config
from app.db.models import ProviderModel


def _to_business_tz(dt: datetime | None) -> datetime:
    tz = timezone(timedelta(hours=int(settings.omnigate_timezone_offset_hours)))
    if dt is None:
        return datetime.now(tz)
    if dt.tzinfo is not None:
        return dt.astimezone(tz)
    return dt


@dataclass
class CostBreakdown:
    cost_cny: float
    free_tokens_consumed: int
    billable_prompt_tokens: int
    billable_cached_tokens: int
    billable_completion_tokens: int
    applied_discount: float
    in_off_peak: bool
    summary: str
    billing_mode: str = "token"
    plugin_name: str = ""
    matched_tier: str = ""
    extracted_metrics: dict[str, Any] | None = None
    formula_used: str = ""
    base_cost_cny: float = 0.0
    extracted_sources: dict[str, str] | None = None


def _parse_hhmm(raw: str, fallback: dt_time) -> dt_time:
    try:
        parts = raw.strip().split(":")
        return dt_time(int(parts[0]) % 24, int(parts[1]) % 60)
    except Exception:
        return fallback


def _is_full_day_range(start_str: str, end_str: str) -> bool:
    return start_str.strip() in {"00:00", "0:00"} and end_str.strip() in {"24:00", "23:59:59"}


def is_in_off_peak(now_time: dt_time, start_str: str, end_str: str) -> bool:
    """支持普通时段（如 00:30-08:30）、全天时段（00:00-24:00）与跨午夜时段（如 22:00-06:00）"""
    if _is_full_day_range(start_str, end_str):
        return True
    start = _parse_hhmm(start_str, dt_time(0, 30))
    end = _parse_hhmm(end_str, dt_time(8, 30))
    if start == end:
        return False
    if start < end:
        return start <= now_time < end
    return now_time >= start or now_time < end


def matches_schedule_rule(now_dt: datetime, days: list[int], start_str: str, end_str: str) -> bool:
    """判断时间是否命中按周+时段规则（days: 1=周一 .. 7=周日；支持 00:00-24:00 与跨午夜时段）"""
    valid_days = {int(d) for d in days if 1 <= int(d) <= 7} if days else {1, 2, 3, 4, 5, 6, 7}
    weekday = now_dt.isoweekday()
    if _is_full_day_range(start_str, end_str):
        return weekday in valid_days
    start = _parse_hhmm(start_str, dt_time(0, 0))
    end = _parse_hhmm(end_str, dt_time(0, 0))
    if start == end:
        return False
    now_time = now_dt.time()
    if start < end:
        return weekday in valid_days and start <= now_time < end
    prev_weekday = 7 if weekday == 1 else weekday - 1
    return (weekday in valid_days and now_time >= start) or (prev_weekday in valid_days and now_time < end)


def parse_schedule_rules(raw_json: str | None) -> list[dict[str, Any]]:
    if not raw_json:
        return []
    try:
        parsed = json.loads(raw_json)
        if isinstance(parsed, list):
            return [r for r in parsed if isinstance(r, dict) and r.get("start") and r.get("end")]
    except json.JSONDecodeError:
        pass
    return []


def is_model_in_off_peak(pm: ProviderModel, now_dt: datetime | None = None) -> bool:
    """
    判断模型当前是否处于低峰优惠阶段：
    - mode == 'peak': 规则中定义的是高峰时段（如周一~五 09:00-12:00, 14:00-18:00），其余所有时间（含周末全天）均为低峰；
    - mode == 'off_peak': 规则中直接定义低峰时段（如每天 00:30-08:30），命中即为低峰。
    """
    if not pm.off_peak_enabled:
        return False
    cur = _to_business_tz(now_dt)
    mode = (getattr(pm, "off_peak_mode", None) or "off_peak").strip().lower()
    rules = parse_schedule_rules(getattr(pm, "off_peak_rules_json", None))

    if rules:
        matched = any(
            matches_schedule_rule(cur, r.get("days", []), str(r.get("start", "")), str(r.get("end", "")))
            for r in rules
        )
        return (not matched) if mode == "peak" else matched

    # Legacy off_peak_start / off_peak_end always defines an off-peak window directly
    return is_in_off_peak(cur.time(), pm.off_peak_start or "00:30", pm.off_peak_end or "08:30")


def calculate_model_cost(
    pm: ProviderModel,
    prompt_tokens: int,
    completion_tokens: int,
    cached_tokens: int = 0,
    cache_write_tokens: int = 0,
    now: datetime | None = None,
    *,
    billing_metrics: dict[str, Any] | None = None,
    request_data: dict[str, Any] | None = None,
    response_data: dict[str, Any] | None = None,
    ws_data: dict[str, Any] | None = None,
) -> CostBreakdown:
    """多维计费：始终免费 -> 多模态/插件自定义规则（或标准 Token + 免费额度抵扣）-> 常规折扣 & 高低峰分时折扣"""
    b_mode = (getattr(pm, "billing_mode", None) or "token").strip().lower() or "token"
    b_config = parse_billing_config(getattr(pm, "billing_config_json", None))

    if getattr(pm, "is_always_free", False):
        return CostBreakdown(
            cost_cny=0.0,
            free_tokens_consumed=0,
            billable_prompt_tokens=0,
            billable_cached_tokens=0,
            billable_completion_tokens=0,
            applied_discount=0.0,
            in_off_peak=False,
            summary="始终免费（¥0）",
            billing_mode=b_mode,
        )

    # Dispatch to pluggable multimodal / matrix / custom formula / realtime WS billing engine
    use_rule_engine = b_mode != "token" or bool(b_config.get("plugin") or b_config.get("formula"))
    if use_rule_engine:
        effective_mode = b_mode
        if effective_mode == "token":
            effective_mode = "plugin" if b_config.get("plugin") else "custom_formula"
        ctx_metrics: dict[str, Any] = {
            "prompt_tokens": max(0, int(prompt_tokens or 0)),
            "completion_tokens": max(0, int(completion_tokens or 0)),
            "cached_tokens": max(0, int(cached_tokens or 0)),
            "cache_write_tokens": max(0, int(cache_write_tokens or 0)),
            "total_tokens": max(0, int(prompt_tokens or 0)) + max(0, int(completion_tokens or 0)),
        }
        if isinstance(billing_metrics, dict):
            ctx_metrics.update(billing_metrics)
        sources = {
            "request": request_data if isinstance(request_data, dict) else {},
            "response": response_data if isinstance(response_data, dict) else {},
            "ws": ws_data if isinstance(ws_data, dict) else {},
            "ctx": ctx_metrics,
        }
        model_prices = {
            "price_in_per_1m": float(pm.price_in_per_1m or 0.0),
            "price_out_per_1m": float(pm.price_out_per_1m or 0.0),
            "price_cache_hit_per_1m": float(pm.price_cache_hit_per_1m or 0.0),
            "price_cache_write_per_1m": float(pm.price_cache_write_per_1m or 0.0),
        }
        rule_res = evaluate_billing_rule(
            billing_mode=effective_mode,
            billing_config=b_config,
            sources=sources,
            model_prices=model_prices,
        )
        cur_dt = _to_business_tz(now)
        in_off_peak = is_model_in_off_peak(pm, cur_dt)
        discount = pm.discount_rate if pm.discount_rate and pm.discount_rate > 0 else 1.0
        if in_off_peak and pm.off_peak_discount and pm.off_peak_discount > 0:
            discount = round(discount * pm.off_peak_discount, 4)

        final_cost = round(rule_res.base_cost_cny * discount, 6)
        notes: list[str] = [rule_res.detail] if rule_res.detail else [f"模式:{effective_mode}"]
        if in_off_peak:
            notes.append(f"低谷时段 {pm.off_peak_discount * 10:g}折")
        elif pm.discount_rate and pm.discount_rate < 1.0:
            notes.append(f"折扣 {pm.discount_rate * 10:g}折")
        suffix = f"（{' · '.join(notes)}）" if notes else ""
        return CostBreakdown(
            cost_cny=final_cost,
            free_tokens_consumed=0,
            billable_prompt_tokens=max(0, int(prompt_tokens or 0)),
            billable_cached_tokens=max(0, int(cached_tokens or 0)),
            billable_completion_tokens=max(0, int(completion_tokens or 0)),
            applied_discount=discount,
            in_off_peak=in_off_peak,
            summary=f"¥{final_cost:.6f}{suffix}",
            billing_mode=effective_mode,
            plugin_name=rule_res.plugin_name,
            matched_tier=rule_res.matched_tier,
            extracted_metrics=rule_res.extracted_metrics,
            formula_used=rule_res.formula_used,
            base_cost_cny=rule_res.base_cost_cny,
            extracted_sources=rule_res.extracted_sources or {},
        )

    total_tokens = max(0, prompt_tokens) + max(0, completion_tokens)
    safe_cached = min(max(0, cached_tokens), max(0, prompt_tokens))
    uncached_prompt = max(0, prompt_tokens - safe_cached)
    safe_cache_write = max(0, cache_write_tokens)

    # 1. Free quota deduction first (like Aliyun Bailian free quota)
    free_remaining = max(0, (pm.free_quota_tokens or 0) - (pm.used_free_tokens or 0))
    free_consumed = min(free_remaining, total_tokens)

    if total_tokens > 0 and free_consumed >= total_tokens and safe_cache_write == 0:
        return CostBreakdown(
            cost_cny=0.0,
            free_tokens_consumed=free_consumed,
            billable_prompt_tokens=0,
            billable_cached_tokens=0,
            billable_completion_tokens=0,
            applied_discount=0.0,
            in_off_peak=False,
            summary=f"免费额度全额抵扣 {free_consumed} tok（¥0）",
        )

    # Partial free quota deduction (deduct proportionally across prompt/completion;
    # cache_write_tokens are not covered by free_quota_tokens so keep b_write unscaled)
    safe_comp = max(0, completion_tokens)
    billable_ratio = (total_tokens - free_consumed) / total_tokens if total_tokens > 0 else 1.0
    b_uncached = uncached_prompt * billable_ratio
    b_cached = safe_cached * billable_ratio
    b_write = safe_cache_write
    b_comp = safe_comp * billable_ratio

    # 2. Base cost before discounts
    cache_hit_price = (
        pm.price_cache_hit_per_1m
        if pm.price_cache_hit_per_1m is not None and pm.price_cache_hit_per_1m >= 0
        else pm.price_in_per_1m
    )
    cache_write_price = pm.price_cache_write_per_1m or 0.0

    raw_cost = (
        (b_uncached / 1_000_000) * pm.price_in_per_1m
        + (b_cached / 1_000_000) * cache_hit_price
        + (b_write / 1_000_000) * cache_write_price
        + (b_comp / 1_000_000) * pm.price_out_per_1m
    )

    # 3. Discount & Off-Peak multiplier
    cur_dt = _to_business_tz(now)
    in_off_peak = is_model_in_off_peak(pm, cur_dt)
    discount = pm.discount_rate if pm.discount_rate and pm.discount_rate > 0 else 1.0
    if in_off_peak and pm.off_peak_discount and pm.off_peak_discount > 0:
        discount = round(discount * pm.off_peak_discount, 4)

    final_cost = round(raw_cost * discount, 6)

    notes: list[str] = []
    if free_consumed > 0:
        notes.append(f"免费抵扣 {free_consumed} tok")
    if safe_cached > 0:
        notes.append(f"缓存命中 {safe_cached} tok")
    if in_off_peak:
        notes.append(f"低谷时段 {pm.off_peak_discount * 10:g}折")
    elif pm.discount_rate and pm.discount_rate < 1.0:
        notes.append(f"折扣 {pm.discount_rate * 10:g}折")
    suffix = f"（{' · '.join(notes)}）" if notes else ""

    return CostBreakdown(
        cost_cny=final_cost,
        free_tokens_consumed=free_consumed,
        billable_prompt_tokens=int(round(b_uncached)),
        billable_cached_tokens=int(round(b_cached)),
        billable_completion_tokens=int(round(b_comp)),
        applied_discount=discount,
        in_off_peak=in_off_peak,
        summary=f"¥{final_cost:.6f}{suffix}",
        base_cost_cny=round(raw_cost, 6),
    )
