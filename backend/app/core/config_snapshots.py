from __future__ import annotations

import json
from typing import Any

from sqlalchemy import delete, desc, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.cluster import cluster_manager
from app.core.plugin_engine import plugin_manager
from app.db.models import ConfigSnapshot, PluginConfig, PromptTemplate, RoutingRule

MAX_SNAPSHOTS = 20


async def export_live_bundle(db: AsyncSession) -> dict[str, Any]:
    plugins = (await db.execute(select(PluginConfig).order_by(PluginConfig.priority, PluginConfig.name))).scalars().all()
    rules = (await db.execute(select(RoutingRule).order_by(RoutingRule.priority, RoutingRule.id))).scalars().all()
    prompts = (await db.execute(select(PromptTemplate).order_by(PromptTemplate.id))).scalars().all()
    return {
        "plugins": [
            {
                "name": p.name,
                "enabled": p.enabled,
                "priority": p.priority,
                "fail_mode": p.fail_mode,
                "config": json.loads(p.config_json or "{}"),
            }
            for p in plugins
        ],
        "routing_rules": [
            {
                "name": r.name,
                "description": r.description,
                "priority": r.priority,
                "enabled": r.enabled,
                "match_model": r.match_model,
                "match_department": r.match_department,
                "match_app_id": r.match_app_id,
                "min_chars": r.min_chars,
                "require_tools": r.require_tools,
                "require_media": r.require_media,
                "target_models": json.loads(r.target_models_json or "[]"),
            }
            for r in rules
        ],
        "prompts": [
            {
                "name": pt.name,
                "description": pt.description,
                "version": pt.version,
                "content": pt.content,
                "target_scope": pt.target_scope,
                "inject_mode": pt.inject_mode,
                "enabled": pt.enabled,
            }
            for pt in prompts
        ],
    }


async def create_config_snapshot(
    db: AsyncSession,
    *,
    actor_username: str = "system",
    change_summary: str = "手动创建快照",
    protect_id: int | None = None,
) -> ConfigSnapshot:
    bundle = await export_live_bundle(db)
    snap = ConfigSnapshot(
        version_tag="v0",
        actor_username=actor_username[:64],
        change_summary=change_summary[:255],
        bundle_json=json.dumps(bundle, ensure_ascii=False),
    )
    db.add(snap)
    await db.flush()
    snap.version_tag = f"v{snap.id}"
    await db.commit()
    await db.refresh(snap)

    # Prune snapshots beyond MAX_SNAPSHOTS while protecting any in-flight rollback target
    all_ids = (
        await db.execute(select(ConfigSnapshot.id).order_by(desc(ConfigSnapshot.id)))
    ).scalars().all()
    if len(all_ids) > MAX_SNAPSHOTS:
        drop_ids = [sid for sid in all_ids[MAX_SNAPSHOTS:] if sid != protect_id]
        if drop_ids:
            await db.execute(delete(ConfigSnapshot).where(ConfigSnapshot.id.in_(drop_ids)))
            await db.commit()

    return snap


def _index_rules_disambiguated(rules: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    counts: dict[str, int] = {}
    indexed: dict[str, dict[str, Any]] = {}
    for r in rules:
        base = str(r.get("name") or "未命名规则")
        n = counts.get(base, 0) + 1
        counts[base] = n
        key = base if n == 1 else f"{base} #{n}"
        indexed[key] = r
    return indexed


def compute_bundle_diff(target_bundle: dict[str, Any], live_bundle: dict[str, Any]) -> dict[str, Any]:
    changes: list[dict[str, Any]] = []

    live_plugins = {p["name"]: p for p in live_bundle.get("plugins", [])}
    snap_plugins = {p["name"]: p for p in target_bundle.get("plugins", [])}
    for name in sorted(set(live_plugins) | set(snap_plugins)):
        lp = live_plugins.get(name)
        sp = snap_plugins.get(name)
        if lp != sp:
            changes.append({"section": "plugin", "name": name, "current": lp, "snapshot": sp})

    live_rules = _index_rules_disambiguated(live_bundle.get("routing_rules", []))
    snap_rules = _index_rules_disambiguated(target_bundle.get("routing_rules", []))
    for name in sorted(set(live_rules) | set(snap_rules)):
        lr = live_rules.get(name)
        sr = snap_rules.get(name)
        if lr != sr:
            changes.append({"section": "routing_rule", "name": name, "current": lr, "snapshot": sr})

    live_prompts = {p["name"]: p for p in live_bundle.get("prompts", [])}
    snap_prompts = {p["name"]: p for p in target_bundle.get("prompts", [])}
    for name in sorted(set(live_prompts) | set(snap_prompts)):
        lp = live_prompts.get(name)
        sp = snap_prompts.get(name)
        if lp != sp:
            changes.append({"section": "prompt", "name": name, "current": lp, "snapshot": sp})

    return {"changed_count": len(changes), "changes": changes}


async def rollback_to_snapshot(
    db: AsyncSession,
    snap: ConfigSnapshot,
    *,
    actor_username: str = "system",
    allow_disable_core_plugins: bool = False,
) -> dict[str, Any]:
    try:
        bundle = json.loads(snap.bundle_json or "{}")
    except json.JSONDecodeError as exc:
        raise ValueError("快照数据已损坏，无法解析 JSON") from exc
    if not isinstance(bundle, dict):
        raise ValueError("快照数据格式不合法")
    target_version = snap.version_tag
    target_snap_id = snap.id
    # Save a pre-rollback safety backup snapshot first (protecting target snapshot from pruning)
    await create_config_snapshot(
        db,
        actor_username=actor_username,
        change_summary=f"回滚至 {target_version} 前自动备份",
        protect_id=target_snap_id,
    )

    restored_plugins = 0
    snap_plugins = bundle.get("plugins")
    if isinstance(snap_plugins, list):
        snap_plugin_names: set[str] = set()
        for p in snap_plugins:
            if not isinstance(p, dict) or not p.get("name"):
                continue
            pname = str(p["name"])
            snap_plugin_names.add(pname)
            row = await db.get(PluginConfig, pname)
            if row is not None:
                target_enabled = bool(p.get("enabled", True))
                target_fail_mode = (
                    str(p.get("fail_mode", "open"))
                    if str(p.get("fail_mode", "open")) in {"open", "closed"}
                    else row.fail_mode
                )
                target_cfg = p.get("config", {})
                if not isinstance(target_cfg, dict):
                    target_cfg = {}
                else:
                    target_cfg = dict(target_cfg)
                if not allow_disable_core_plugins and pname in {"auth_quota", "billing_audit"}:
                    if not target_enabled:
                        target_enabled = True
                    if pname == "auth_quota":
                        target_fail_mode = "closed"
                        for sec_key in ("check_budget", "reject_disabled_key", "enforce_model_whitelist"):
                            if target_cfg.get(sec_key) is False:
                                target_cfg[sec_key] = True
                row.enabled = target_enabled
                row.priority = int(p.get("priority", 50))
                row.fail_mode = target_fail_mode
                row.config_json = json.dumps(target_cfg, ensure_ascii=False)
                restored_plugins += 1
        # Disable any plugin added after the snapshot was taken (except core auth/billing)
        all_live_plugins = (await db.execute(select(PluginConfig))).scalars().all()
        for live_p in all_live_plugins:
            if live_p.name not in snap_plugin_names and live_p.name not in {"auth_quota", "billing_audit"}:
                live_p.enabled = False

    # Restore routing rules cleanly only when snapshot contains a valid list
    restored_rules = 0
    if isinstance(bundle.get("routing_rules"), list):
        await db.execute(delete(RoutingRule))
        await db.flush()
        for r in bundle["routing_rules"]:
            if not isinstance(r, dict):
                continue
            db.add(
                RoutingRule(
                    name=str(r.get("name") or "未命名规则"),
                    description=str(r.get("description") or ""),
                    priority=int(r.get("priority", 10)),
                    enabled=bool(r.get("enabled", True)),
                    match_model=str(r.get("match_model") or "*"),
                    match_department=str(r.get("match_department") or ""),
                    match_app_id=r.get("match_app_id"),
                    min_chars=int(r.get("min_chars", 0)),
                    require_tools=bool(r.get("require_tools", False)),
                    require_media=bool(r.get("require_media", False)),
                    target_models_json=json.dumps(r.get("target_models", []), ensure_ascii=False),
                )
            )
            restored_rules += 1

    # Restore prompt templates cleanly only when snapshot contains a valid list
    restored_prompts = 0
    if isinstance(bundle.get("prompts"), list):
        await db.execute(delete(PromptTemplate))
        await db.flush()
        seen_prompt_names: set[str] = set()
        for pt in bundle["prompts"]:
            if not isinstance(pt, dict):
                continue
            clean_pt_name = str(pt.get("name") or "").strip()
            if not clean_pt_name or clean_pt_name in seen_prompt_names:
                continue
            seen_prompt_names.add(clean_pt_name)
            db.add(
                PromptTemplate(
                    name=clean_pt_name,
                    description=str(pt.get("description") or ""),
                    version=int(pt.get("version", 1)),
                    content=str(pt.get("content") or ""),
                    target_scope=str(pt.get("target_scope") or "global"),
                    inject_mode=str(pt.get("inject_mode") or "prepend"),
                    enabled=bool(pt.get("enabled", True)),
                )
            )
            restored_prompts += 1

    await db.commit()
    await plugin_manager.sync_from_db(db)
    await cluster_manager.broadcast_reload("plugins")
    return {
        "ok": True,
        "restored_version": target_version,
        "restored_plugins": restored_plugins,
        "restored_rules": restored_rules,
        "restored_prompts": restored_prompts,
    }


def serialize_snapshot(snap: ConfigSnapshot) -> dict[str, Any]:
    try:
        bundle = json.loads(snap.bundle_json or "{}")
        if not isinstance(bundle, dict):
            bundle = {}
    except json.JSONDecodeError:
        bundle = {}
    return {
        "id": snap.id,
        "version_tag": snap.version_tag,
        "actor_username": snap.actor_username,
        "change_summary": snap.change_summary,
        "plugin_count": len(bundle.get("plugins", [])),
        "rule_count": len(bundle.get("routing_rules", [])),
        "prompt_count": len(bundle.get("prompts", [])),
        "created_at": snap.created_at.isoformat() if snap.created_at else None,
    }
