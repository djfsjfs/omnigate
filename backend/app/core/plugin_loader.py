from __future__ import annotations

import ast
import builtins as _py_builtins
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

# Strict allowlists for external plugins (B-01: prevent blocklist gaps & alias bypasses)
ALLOWED_EXTERNAL_STDLIB_MODULES: frozenset[str] = frozenset(
    {
        "__future__",
        "typing",
        "re",
        "json",
        "math",
        "time",
        "datetime",
        "hashlib",
        "hmac",
        "base64",
        "dataclasses",
        "collections",
        "functools",
        "itertools",
        "decimal",
        "statistics",
        "string",
        "enum",
        "copy",
        "unicodedata",
        "bisect",
        "heapq",
        "uuid",
    }
)
ALLOWED_EXTERNAL_APP_MODULES: frozenset[str] = frozenset(
    {
        "app.core.plugin_engine",
        "app.core.errors",
        "app.core.billing_rules",
        "app.core.protocol_plugins",
    }
)
FORBIDDEN_PLUGIN_NAMES: frozenset[str] = frozenset(
    {
        "eval",
        "exec",
        "compile",
        "__import__",
        "open",
        "breakpoint",
        "globals",
        "locals",
        "vars",
        "getattr",
        "setattr",
        "delattr",
        "input",
        "dir",
        "help",
        "memoryview",
        "__builtins__",
        "__loader__",
        "__spec__",
        "__build_class__",
    }
)
_ALLOWED_PLUGIN_DUNDER_NAMES: frozenset[str] = frozenset({"__name__", "__doc__", "__annotations__"})
_ALLOWED_PLUGIN_DUNDER_ATTRS: frozenset[str] = frozenset({"__init__", "__str__", "__repr__", "__len__"})


def _is_allowed_import(mod_name: str) -> bool:
    clean = (mod_name or "").strip()
    if not clean:
        return False
    if clean in ALLOWED_EXTERNAL_APP_MODULES:
        return True
    root = clean.split(".", 1)[0]
    if root == "app":
        return clean in ALLOWED_EXTERNAL_APP_MODULES
    return root in ALLOWED_EXTERNAL_STDLIB_MODULES


def validate_external_plugin_ast(code: str, filename: str) -> None:
    """Strict allowlist AST security guard shared by Plugin IDE API and runtime loader."""
    try:
        tree = ast.parse(code, filename=filename, mode="exec")
    except SyntaxError as exc:
        raise ValueError(f"Python 语法检查未通过（第 {exc.lineno} 行）：{exc.msg}") from exc

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                mod_name = (alias.name or "").strip()
                if not _is_allowed_import(mod_name):
                    raise ValueError(
                        f"安全策略拦截：外部插件禁止导入未在白名单中的模块「{mod_name}」"
                    )
        elif isinstance(node, ast.ImportFrom):
            mod_name = (node.module or "").strip()
            if node.level > 0 or not _is_allowed_import(mod_name):
                raise ValueError(
                    f"安全策略拦截：外部插件禁止从「{mod_name or '.'}」导入模块"
                )
            for alias in node.names:
                if (alias.name or "").strip() == "*":
                    raise ValueError(f"安全策略拦截：外部插件禁止通配符导入「from {mod_name} import *」")
                if (alias.name or "").strip() in FORBIDDEN_PLUGIN_NAMES:
                    raise ValueError(f"安全策略拦截：外部插件禁止导入受限符号「{alias.name}」")
        elif isinstance(node, ast.Name):
            name_id = node.id
            if name_id in FORBIDDEN_PLUGIN_NAMES:
                raise ValueError(
                    f"安全策略拦截：外部插件禁止引用高危内置函数或符号「{name_id}」"
                )
            if name_id.startswith("__") and name_id not in _ALLOWED_PLUGIN_DUNDER_NAMES:
                raise ValueError(
                    f"安全策略拦截：外部插件禁止引用受限双下划线标识符「{name_id}」"
                )
        elif isinstance(node, ast.Attribute):
            attr = node.attr
            if attr in FORBIDDEN_PLUGIN_NAMES:
                raise ValueError(
                    f"安全策略拦截：外部插件禁止访问高危属性「{attr}」"
                )
            if attr.startswith("__") and attr not in _ALLOWED_PLUGIN_DUNDER_ATTRS:
                raise ValueError(
                    f"安全策略拦截：外部插件禁止访问受限反射属性「{attr}」"
                )


def _build_restricted_plugin_builtins() -> dict[str, Any]:
    """Restricted __builtins__ namespace enforced at runtime during exec_module."""
    safe_builtins: dict[str, Any] = {}
    for key, val in vars(_py_builtins).items():
        if key in FORBIDDEN_PLUGIN_NAMES and key != "__build_class__":
            continue
        safe_builtins[key] = val

    orig_import = _py_builtins.__import__

    def _safe_import(name: str, globals=None, locals=None, fromlist=(), level: int = 0):
        if level != 0 or not _is_allowed_import(name):
            raise ImportError(f"安全策略拦截：外部插件运行时禁止导入模块「{name}」")
        return orig_import(name, globals, locals, fromlist, level)

    safe_builtins["__import__"] = _safe_import
    safe_builtins["__build_class__"] = _py_builtins.__build_class__
    return safe_builtins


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
            source_code = py_file.read_text(encoding="utf-8")
            validate_external_plugin_ast(source_code, py_file.name)
            sys.modules.pop(mod_name, None)
            spec = importlib.util.spec_from_file_location(mod_name, py_file)
            if spec is None or spec.loader is None:
                errors.append({"file": py_file.name, "error": "无法创建模块加载器"})
                continue
            module = importlib.util.module_from_spec(spec)
            module.__dict__["__builtins__"] = _build_restricted_plugin_builtins()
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
