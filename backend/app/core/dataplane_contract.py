from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.async_protocols import parse_execution_config
from app.core.billing_rules import VALID_BILLING_MODES, parse_billing_config
from app.core.fast_json import JSON_ENGINE, fast_dumps
from app.core.kernel import gateway_kernel
from app.core.plugin_engine import PIPELINE_STAGES, plugin_manager
from app.core.protocol_plugins import inbound_protocol_registry
from app.core.tokenizer import TOKENIZER_ENGINE
from app.db.models import (
    DepartmentBudget,
    Provider,
    ProviderModel,
    RoutingRule,
    VirtualKey,
)

DATAPLANE_CONTRACT_VERSION = "1.0.0"

# Canonical Redis coordination contract shared between Phase 1 (Python) and Phase 2 (Go Data Plane).
# Patterns match RedisClusterBackend._k() verbatim (`omnigate:cluster:{<name>}:<kind>`).
REDIS_COORDINATION_CONTRACT: dict[str, Any] = {
    "pubsub_channel": "omnigate:cluster:events",
    "rate_limit_key_pattern": "omnigate:rl:{<tenant_tag>}:<rpm|tpm>:<bucket>",
    "rate_limit_noop_pattern": "omnigate:rl:{<tenant_tag>}:_noop_<rpm|tpm>",
    "concurrency_key_pattern": "omnigate:cluster:{app:<app_id>}:conc",
    "budget_inflight_zset_pattern": "omnigate:cluster:{<scope>}:budz",
    "budget_inflight_hash_pattern": "omnigate:cluster:{<scope>}:budh",
    "budget_inflight_scale": 1_000_000,
    "jwt_revoked_flag_pattern": "omnigate:cluster:{jwt_revoked:<jti>}:flag",
    "reload_topics": [
        "plugins",
        "external_plugins",
        "log_storage",
        "otel",
        "quality",
        "replay",
        "alerts",
        "cache_clear",
        "batch_cancel",
        "circuit_breaker",
    ],
}


async def build_dataplane_snapshot(db: AsyncSession) -> dict[str, Any]:
    """Compile a versioned, secret-safe DataPlaneConfigBundle v1 for Go/peer data-plane sync."""
    await plugin_manager.sync_from_db(db)

    providers = (
        await db.execute(
            select(Provider)
            .options(selectinload(Provider.api_keys))
            .where(Provider.enabled.is_(True))
            .order_by(Provider.id)
        )
    ).scalars().all()

    models = (
        await db.execute(
            select(ProviderModel)
            .where(ProviderModel.enabled.is_(True))
            .order_by(ProviderModel.model_name, ProviderModel.priority, ProviderModel.id)
        )
    ).scalars().all()

    apps = (
        await db.execute(
            select(VirtualKey)
            .options(selectinload(VirtualKey.model_grants))
            .where(VirtualKey.active.is_(True))
            .order_by(VirtualKey.id)
        )
    ).scalars().all()

    routing_rules = (
        await db.execute(
            select(RoutingRule)
            .where(RoutingRule.enabled.is_(True))
            .order_by(RoutingRule.priority, RoutingRule.id)
        )
    ).scalars().all()

    dept_budgets = (
        await db.execute(select(DepartmentBudget).order_by(DepartmentBudget.id))
    ).scalars().all()

    bundle_body: dict[str, Any] = {
        "contract_version": DATAPLANE_CONTRACT_VERSION,
        "pipeline_stages": [s.to_dict() for s in PIPELINE_STAGES],
        "plugins": [
            {
                "name": r.plugin.name,
                "stage": r.stage,
                "stage_order": r.stage_order,
                "phase": r.plugin.phase,
                "priority": r.priority,
                "enabled": r.enabled,
                "fail_mode": r.fail_mode,
                "kernel_invariant": bool(getattr(r.plugin, "kernel_invariant", False)),
                "is_external": plugin_manager.is_external(r.plugin.name),
                "config": r.config,
            }
            for r in plugin_manager.resolve_all(None)
        ],
        "protocols": inbound_protocol_registry.list_protocols(),
        "providers": [
            {
                "id": p.id,
                "name": p.name,
                "adapter_type": p.adapter_type,
                "base_url": p.base_url,
                "api_version": getattr(p, "api_version", "") or "",
                "region_tag": getattr(p, "region_tag", "") or "",
                "timeout_sec": p.timeout_sec,
                "active_key_ids": [k.id for k in (p.api_keys or []) if k.enabled],
            }
            for p in providers
        ],
        "models": [
            {
                "id": m.id,
                "provider_id": m.provider_id,
                "model_name": m.model_name,
                "upstream_model": m.upstream_model,
                "upstream_endpoint_override": getattr(m, "upstream_endpoint_override", "") or "",
                "priority": m.priority,
                "traffic_weight": int(getattr(m, "traffic_weight", 0) or 0),
                "ttft_timeout_sec": int(getattr(m, "ttft_timeout_sec", 0) or 0),
                "bound_key_id": m.bound_key_id,
                "fallback_to_backup_keys": bool(m.fallback_to_backup_keys),
                "input_modalities": [
                    s.strip().lower() for s in str(getattr(m, "input_modalities", "text") or "text").split(",") if s.strip()
                ],
                "output_modalities": [
                    s.strip().lower() for s in str(getattr(m, "output_modalities", "text") or "text").split(",") if s.strip()
                ],
                "execution_mode": (
                    "async"
                    if str(parse_execution_config(getattr(m, "execution_config_json", "{}")).get("execution_mode") or "sync")
                    .strip()
                    .lower()
                    == "async"
                    else "sync"
                ),
                "execution_config": parse_execution_config(getattr(m, "execution_config_json", "{}")),
                "is_always_free": bool(getattr(m, "is_always_free", False)),
                "free_quota_tokens": int(getattr(m, "free_quota_tokens", 0) or 0),
                "stop_on_free_exhausted": bool(getattr(m, "stop_on_free_exhausted", False)),
                "billing_mode": getattr(m, "billing_mode", "token") or "token",
                "billing_config": parse_billing_config(getattr(m, "billing_config_json", "{}")),
                "price_in_per_1m": float(m.price_in_per_1m or 0.0),
                "price_out_per_1m": float(m.price_out_per_1m or 0.0),
                "price_cache_hit_per_1m": float(m.price_cache_hit_per_1m or 0.0),
                "price_cache_write_per_1m": float(getattr(m, "price_cache_write_per_1m", 0.0) or 0.0),
                "discount_rate": float(m.discount_rate or 1.0),
                "off_peak_enabled": bool(m.off_peak_enabled),
                "off_peak_discount": float(m.off_peak_discount or 0.5),
            }
            for m in models
        ],
        "routing_rules": [
            {
                "id": r.id,
                "name": r.name,
                "priority": r.priority,
                "match_model": r.match_model,
                "match_department": r.match_department,
                "match_app_id": r.match_app_id,
                "min_chars": r.min_chars,
                "require_tools": bool(r.require_tools),
                "require_media": bool(r.require_media),
                "target_models": json.loads(r.target_models_json or "[]"),
            }
            for r in routing_rules
        ],
        "apps": [
            {
                "id": a.id,
                "name": a.name,
                "key_hash": a.key_hash,
                "secondary_key_hash": getattr(a, "secondary_key_hash", "") or "",
                "secondary_key_expires_at": (
                    a.secondary_key_expires_at.isoformat() if getattr(a, "secondary_key_expires_at", None) else None
                ),
                "department": a.department or "默认部门",
                "budget_cny": float(a.budget_cny or 0.0),
                "budget_period": a.budget_period or "total",
                "soft_budget_pct": int(getattr(a, "soft_budget_pct", 0) or 0),
                "downgrade_model": getattr(a, "downgrade_model", "") or "",
                "rpm_limit": int(a.rpm_limit or 0),
                "tpm_limit": int(a.tpm_limit or 0),
                "max_concurrency": int(getattr(a, "max_concurrency", 0) or 0),
                "ip_whitelist": a.ip_whitelist or "",
                "allowed_regions": getattr(a, "allowed_regions", "") or "",
                "model_access_mode": a.model_access_mode or "all",
                "grants": [
                    {
                        "model_name": g.model_name,
                        "enabled": bool(g.enabled),
                        "rpm_limit_override": g.rpm_limit_override,
                        "tpm_limit_override": g.tpm_limit_override,
                    }
                    for g in (a.model_grants or [])
                ],
            }
            for a in apps
        ],
        "department_budgets": [
            {
                "id": d.id,
                "department": d.department,
                "budget_cny": float(d.budget_cny or 0.0),
                "budget_period": d.budget_period or "monthly",
                "soft_budget_pct": int(getattr(d, "soft_budget_pct", 0) or 0),
                "downgrade_model": getattr(d, "downgrade_model", "") or "",
            }
            for d in dept_budgets
        ],
        "billing_modes": sorted(VALID_BILLING_MODES),
        "async_tasks_contract": {
            "ledger_table": "gateway_tasks",
            "submit_endpoint": "/v1/videos/generations",
            "poll_endpoints": ["/v1/videos/generations/{task_id}", "/v1/tasks/{task_id}"],
            "cancel_endpoints": ["/v1/videos/generations/{task_id}", "/v1/tasks/{task_id}"],
            "billing_semantics": "two_phase_cas_freeze_settle_refund",
            "model_discovery_fields": ["execution_mode", "endpoints"],
        },
        "redis_contract": REDIS_COORDINATION_CONTRACT,
    }

    canonical = fast_dumps(bundle_body)
    revision = hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]
    return {
        "revision": revision,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "runtime": {
            "json_engine": JSON_ENGINE,
            "tokenizer_engine": TOKENIZER_ENGINE,
            "kernel": gateway_kernel.status_snapshot(),
        },
        **bundle_body,
    }
