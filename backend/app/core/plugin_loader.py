from __future__ import annotations

import importlib.util
import inspect
import sys
from pathlib import Path
from typing import Any

from app.config import settings
from app.core.billing_rules import BaseBillingRulePlugin, billing_rule_registry
from app.core.plugin_engine import BasePlugin, plugin_manager
from app.core.protocol_plugins import BaseInboundProtocolPlugin, inbound_protocol_registry

_BACKEND_ROOT = Path(__file__).resolve().parents[2]


def resolve_plugins_dir(custom_dir: str | Path | None = None) -> Path:
    raw = custom_dir if custom_dir is not None else settings.omnigate_plugins_dir
    path = Path(raw)
    if not path.is_absolute():
        path = _BACKEND_ROOT / path
    return path


def load_external_plugins(custom_dir: str | Path | None = None) -> dict[str, Any]:
    """
    动态扫描并热加载 plugins_ext/*.py 中的外部插件。
    任何继承 BasePlugin 且定义了唯一 name 的类都会自动注册进 plugin_manager。
    单个插件语法/运行异常不会拖垮网关，而是收集到 errors 列表中返回。
    """
    target_dir = resolve_plugins_dir(custom_dir)
    # Preserve existing _global_configs across reload so DB-synced enabled/priority/config values
    # do not momentarily revert to plugin class defaults before sync_from_db() completes.
    plugin_manager.unregister_external(preserve_configs=True)
    billing_rule_registry.unregister_external()
    inbound_protocol_registry.unregister_external()
    # Purge stale omnigate_ext.* module cache entries so deleted files never linger in sys.modules
    for mod_key in [k for k in list(sys.modules.keys()) if k.startswith("omnigate_ext.")]:
        sys.modules.pop(mod_key, None)

    loaded: list[dict[str, str]] = []
    errors: list[dict[str, str]] = []

    if not target_dir.exists() or not target_dir.is_dir():
        plugin_manager.prune_orphaned_configs()
        return {
            "plugins_dir": str(target_dir),
            "loaded": loaded,
            "errors": errors,
        }

    resolved_root = target_dir.resolve()
    for py_file in sorted(target_dir.glob("*.py")):
        if py_file.name.startswith("_"):
            continue
        if py_file.is_symlink() or py_file.resolve().parent != resolved_root:
            errors.append({"file": py_file.name, "error": "安全策略拦截：禁止加载符号链接或越界插件文件"})
            continue
        mod_name = f"omnigate_ext.{py_file.stem}"
        try:
            sys.modules.pop(mod_name, None)
            spec = importlib.util.spec_from_file_location(mod_name, py_file)
            if spec is None or spec.loader is None:
                errors.append({"file": py_file.name, "error": "无法创建模块加载器"})
                continue
            module = importlib.util.module_from_spec(spec)
            sys.modules[mod_name] = module
            before_billing_names = {p["name"] for p in billing_rule_registry.list_plugins()}
            before_proto_names = {p["name"] for p in inbound_protocol_registry.list_protocols()}
            spec.loader.exec_module(module)
            after_billing_names = {p["name"] for p in billing_rule_registry.list_plugins()}
            after_proto_names = {p["name"] for p in inbound_protocol_registry.list_protocols()}
            registered_during_exec = after_billing_names - before_billing_names
            registered_protos_during_exec = after_proto_names - before_proto_names

            found_in_file = 0
            for bname in sorted(registered_during_exec):
                bplug = billing_rule_registry.get(bname)
                if bplug is not None:
                    loaded.append(
                        {
                            "name": bplug.name,
                            "title": bplug.title or bplug.name,
                            "file": py_file.name,
                            "kind": "billing_rule_plugin",
                        }
                    )
                    found_in_file += 1
            for pname in sorted(registered_protos_during_exec):
                pplug = inbound_protocol_registry.get(pname)
                if pplug is not None:
                    loaded.append(
                        {
                            "name": pplug.name,
                            "title": pplug.title or pplug.name,
                            "file": py_file.name,
                            "kind": "inbound_protocol_plugin",
                        }
                    )
                    found_in_file += 1
            for _, obj in inspect.getmembers(module, inspect.isclass):
                if (
                    issubclass(obj, BasePlugin)
                    and obj is not BasePlugin
                    and obj.__module__ == mod_name
                    and getattr(obj, "name", "")
                ):
                    instance = obj()
                    existing_names = {p.name for p in plugin_manager.all_plugins()}
                    if instance.name in existing_names:
                        conflict_kind = "已加载扩展插件" if plugin_manager.is_external(instance.name) else "内置核心插件"
                        errors.append(
                            {
                                "file": py_file.name,
                                "error": f"插件名 '{instance.name}' 与{conflict_kind}冲突，禁止覆盖",
                            }
                        )
                        continue
                    if not instance.file_path:
                        instance.file_path = f"plugins_ext/{py_file.name}"
                    plugin_manager.register(instance, external=True)
                    loaded.append(
                        {
                            "name": instance.name,
                            "title": instance.title or instance.name,
                            "file": py_file.name,
                            "kind": "gateway_plugin",
                        }
                    )
                    found_in_file += 1
                elif (
                    issubclass(obj, BaseBillingRulePlugin)
                    and obj is not BaseBillingRulePlugin
                    and obj.__module__ == mod_name
                    and getattr(obj, "name", "")
                ):
                    b_instance = obj()
                    if b_instance.name in registered_during_exec:
                        # Already registered via register_billing_rule_plugin() at module import time
                        continue
                    if billing_rule_registry.get(b_instance.name) is not None:
                        conflict_kind = (
                            "已加载扩展计费插件"
                            if billing_rule_registry.is_external(b_instance.name)
                            else "内置计费插件"
                        )
                        errors.append(
                            {
                                "file": py_file.name,
                                "error": f"计费插件名 '{b_instance.name}' 与{conflict_kind}冲突，禁止覆盖",
                            }
                        )
                        continue
                    billing_rule_registry.register(b_instance, external=True)
                    loaded.append(
                        {
                            "name": b_instance.name,
                            "title": b_instance.title or b_instance.name,
                            "file": py_file.name,
                            "kind": "billing_rule_plugin",
                        }
                    )
                    found_in_file += 1
                elif (
                    issubclass(obj, BaseInboundProtocolPlugin)
                    and obj is not BaseInboundProtocolPlugin
                    and obj.__module__ == mod_name
                    and getattr(obj, "name", "")
                ):
                    p_instance = obj()
                    if p_instance.name in registered_protos_during_exec:
                        continue
                    if inbound_protocol_registry.get(p_instance.name) is not None:
                        conflict_kind = (
                            "已加载扩展协议插件"
                            if inbound_protocol_registry.is_external(p_instance.name)
                            else "内置协议"
                        )
                        errors.append(
                            {
                                "file": py_file.name,
                                "error": f"协议插件名 '{p_instance.name}' 与{conflict_kind}冲突，禁止覆盖",
                            }
                        )
                        continue
                    inbound_protocol_registry.register(p_instance, external=True)
                    loaded.append(
                        {
                            "name": p_instance.name,
                            "title": p_instance.title or p_instance.name,
                            "file": py_file.name,
                            "kind": "inbound_protocol_plugin",
                        }
                    )
                    found_in_file += 1

            if found_in_file == 0:
                errors.append(
                    {
                        "file": py_file.name,
                        "error": "未发现继承 BasePlugin / BaseBillingRulePlugin / BaseInboundProtocolPlugin 的有效插件类",
                    }
                )
        except Exception as exc:
            sys.modules.pop(mod_name, None)
            errors.append({"file": py_file.name, "error": str(exc)})

    plugin_manager.prune_orphaned_configs()
    return {
        "plugins_dir": str(target_dir),
        "loaded": loaded,
        "errors": errors,
    }


async def sync_external_plugins_from_db(
    db: Any,
    *,
    deleted_filename: str = "",
    custom_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Synchronize DB-persisted ExternalPluginSource rows to local plugins_ext/ and hot-reload (cluster-safe)."""
    import re
    from sqlalchemy import select
    from app.db.models import ExternalPluginSource

    safe_re = re.compile(r"^[A-Za-z][A-Za-z0-9_]{1,63}\.py$")
    target_dir = resolve_plugins_dir(custom_dir)
    target_dir.mkdir(parents=True, exist_ok=True)
    resolved_root = target_dir.resolve()

    if deleted_filename and safe_re.match(deleted_filename):
        del_path = target_dir / deleted_filename
        if del_path.exists() and not del_path.is_symlink() and del_path.resolve().parent == resolved_root:
            try:
                del_path.unlink()
            except OSError:
                pass

    rows = (await db.execute(select(ExternalPluginSource))).scalars().all()
    for row in rows:
        fname = (row.filename or "").strip()
        if not safe_re.match(fname) or not (row.code or "").strip():
            continue
        dest = target_dir / fname
        if dest.is_symlink() or dest.resolve().parent != resolved_root:
            continue
        current = dest.read_text(encoding="utf-8") if dest.exists() else None
        if current != row.code:
            dest.write_text(row.code, encoding="utf-8")

    return load_external_plugins(custom_dir)
