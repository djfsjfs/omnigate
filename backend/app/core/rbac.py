from __future__ import annotations

from typing import Any

# Grouped canonical permission catalog (Resource:Action)
PERMISSION_GROUPS: list[dict[str, Any]] = [
    {
        "group": "模型接入",
        "items": [
            {"code": "providers:read", "label": "查看供应商与 Key", "description": "查看上游供应商地址、Key 脱敏信息与熔断状态"},
            {"code": "providers:write", "label": "管理供应商与 Key", "description": "新增/编辑/删除供应商与 API Key、测试连通及手动熔断"},
            {"code": "models:read", "label": "查看模型目录", "description": "查看对外模型列表、规格参数与高低峰计费配置"},
            {"code": "models:write", "label": "管理模型配置", "description": "新增/编辑/删除模型、绑定主 Key 及调整定价规则"},
        ],
    },
    {
        "group": "网关治理",
        "items": [
            {"code": "plugins:read", "label": "查看策略中心", "description": "查看内置与外部扩展插件状态及执行顺序"},
            {"code": "plugins:write", "label": "编排与修改策略", "description": "启停策略、调整优先级、修改策略参数与清空缓存"},
            {"code": "plugins:ide", "label": "在线编辑插件源码", "description": "浏览、编写、删除 plugins_ext/*.py 并热重载"},
            {"code": "prompts:read", "label": "查看 Prompt 模板", "description": "查看集中式系统提示词模板与版本信息"},
            {"code": "prompts:write", "label": "管理 Prompt 模板", "description": "新建/编辑/启停/删除系统提示词模板"},
        ],
    },
    {
        "group": "应用与调试",
        "items": [
            {"code": "apps:read", "label": "查看应用与用量", "description": "查看接入应用列表与预算消耗（受数据范围约束）"},
            {"code": "apps:write", "label": "管理应用与密钥", "description": "创建/编辑/停用应用并重置 App Key"},
            {"code": "apps:grant", "label": "配置模型授权与限流", "description": "修改应用的模型白名单及单模型 RPM/TPM 限流"},
            {"code": "tester:use", "label": "使用在线调试与 Arena", "description": "在在线调试台及多模型对比中发起测试调用"},
        ],
    },
    {
        "group": "观测、账单与告警",
        "items": [
            {"code": "overview:read", "label": "查看监控大盘", "description": "查看请求趋势、模型分布与预算监控图表"},
            {"code": "logs:read", "label": "查看代理审计日志", "description": "查看代理调用记录与策略链路详情（受数据范围约束）"},
            {"code": "billing:export", "label": "导出成本对账单", "description": "导出 Excel 兼容 CSV 费用对账明细"},
            {"code": "alerts:write", "label": "管理 Webhook 告警", "description": "新增/编辑/测试/删除飞书、钉钉、企微告警通道"},
        ],
    },
    {
        "group": "权限与合规",
        "items": [
            {"code": "rbac:manage", "label": "管理成员与自定义角色", "description": "新增/编辑成员、配置角色权限矩阵与数据范围"},
            {"code": "admin_audit:read", "label": "查看管理操作审计", "description": "查看管理员配置变更的历史操作审计记录"},
        ],
    },
]

ALL_PERMISSION_CODES: list[str] = [
    item["code"] for grp in PERMISSION_GROUPS for item in grp["items"]
]
PERMISSION_LABEL_MAP: dict[str, str] = {
    item["code"]: item["label"] for grp in PERMISSION_GROUPS for item in grp["items"]
}
RESERVED_SUPER_ROLE_CODES: frozenset[str] = frozenset({"super_admin", "admin"})

DEFAULT_SYSTEM_ROLES: list[dict[str, Any]] = [
    {
        "code": "super_admin",
        "name": "超级管理员",
        "description": "拥有平台全部功能权限与全量数据视野，可管理自定义角色、成员与插件源码。",
        "is_system": True,
        "data_scope": "all",
        "permissions": ["*"],
    },
    {
        "code": "ops_engineer",
        "name": "平台模型运维",
        "description": "负责上游供应商、API Key 容灾、模型计费、策略编排与告警通道维护，不管理成员权限。",
        "is_system": True,
        "data_scope": "all",
        "permissions": [
            "providers:read",
            "providers:write",
            "models:read",
            "models:write",
            "plugins:read",
            "plugins:write",
            "prompts:read",
            "prompts:write",
            "apps:read",
            "tester:use",
            "overview:read",
            "logs:read",
            "alerts:write",
            "admin_audit:read",
        ],
    },
    {
        "code": "developer",
        "name": "业务开发者",
        "description": "默认仅可见并管理自己名下或被分配的业务应用、发起在线调试与查看对应调用日志。",
        "is_system": True,
        "data_scope": "own",
        "permissions": [
            "models:read",
            "plugins:read",
            "prompts:read",
            "apps:read",
            "apps:write",
            "tester:use",
            "overview:read",
            "logs:read",
        ],
    },
    {
        "code": "auditor",
        "name": "财务与安全审计",
        "description": "全平台只读视图 + 成本对账单 CSV 导出与管理操作审计，不可修改任何配置。",
        "is_system": True,
        "data_scope": "all",
        "permissions": [
            "providers:read",
            "models:read",
            "plugins:read",
            "prompts:read",
            "apps:read",
            "overview:read",
            "logs:read",
            "billing:export",
            "admin_audit:read",
        ],
    },
]


DEFAULT_SYSTEM_MENUS: list[dict[str, Any]] = [
    # 1. 接入与路由
    {
        "code": "dir_access",
        "parent_code": None,
        "name": "接入与路由",
        "node_type": "directory",
        "route_type": "builtin",
        "component_key": "",
        "perm_code": "",
        "icon": "layers",
        "sort_order": 10,
        "description": "上游供应商接入、多 Key 容灾与对外模型目录",
    },
    {
        "code": "menu_providers",
        "parent_code": "dir_access",
        "name": "供应商管理",
        "node_type": "menu",
        "route_type": "builtin",
        "component_key": "providers",
        "perm_code": "providers:read",
        "icon": "server",
        "sort_order": 10,
        "description": "查看上游供应商地址、API Key 脱敏信息与熔断状态",
    },
    {
        "code": "btn_providers_write",
        "parent_code": "menu_providers",
        "name": "管理供应商与 Key",
        "node_type": "button",
        "route_type": "builtin",
        "component_key": "",
        "perm_code": "providers:write",
        "icon": "",
        "sort_order": 10,
        "description": "新增/编辑/删除供应商与 API Key、测试连通及手动熔断",
    },
    {
        "code": "menu_models",
        "parent_code": "dir_access",
        "name": "模型管理",
        "node_type": "menu",
        "route_type": "builtin",
        "component_key": "models",
        "perm_code": "models:read",
        "icon": "cpu",
        "sort_order": 20,
        "description": "查看对外模型列表、规格参数与高低峰计费配置",
    },
    {
        "code": "btn_models_write",
        "parent_code": "menu_models",
        "name": "管理模型配置",
        "node_type": "button",
        "route_type": "builtin",
        "component_key": "",
        "perm_code": "models:write",
        "icon": "",
        "sort_order": 10,
        "description": "新增/编辑/删除模型、绑定主 Key 及调整定价规则",
    },
    # 2. 策略与治理
    {
        "code": "dir_governance",
        "parent_code": None,
        "name": "策略与治理",
        "node_type": "directory",
        "route_type": "builtin",
        "component_key": "",
        "perm_code": "",
        "icon": "shield",
        "sort_order": 20,
        "description": "网关插件管线编排、外部插件源码与集中式 Prompt 模板",
    },
    {
        "code": "menu_plugins",
        "parent_code": "dir_governance",
        "name": "策略中心",
        "node_type": "menu",
        "route_type": "builtin",
        "component_key": "plugins",
        "perm_code": "plugins:read",
        "icon": "sliders",
        "sort_order": 10,
        "description": "查看内置与外部扩展插件状态及执行顺序",
    },
    {
        "code": "btn_plugins_write",
        "parent_code": "menu_plugins",
        "name": "编排与修改策略",
        "node_type": "button",
        "route_type": "builtin",
        "component_key": "",
        "perm_code": "plugins:write",
        "icon": "",
        "sort_order": 10,
        "description": "启停策略、调整优先级、修改策略参数与清空缓存",
    },
    {
        "code": "btn_plugins_ide",
        "parent_code": "menu_plugins",
        "name": "在线编辑插件源码",
        "node_type": "button",
        "route_type": "builtin",
        "component_key": "",
        "perm_code": "plugins:ide",
        "icon": "",
        "sort_order": 20,
        "description": "浏览、编写、删除 plugins_ext/*.py 并热重载",
    },
    {
        "code": "menu_prompts",
        "parent_code": "dir_governance",
        "name": "Prompt 模板",
        "node_type": "menu",
        "route_type": "builtin",
        "component_key": "prompts",
        "perm_code": "prompts:read",
        "icon": "file-text",
        "sort_order": 20,
        "description": "查看集中式系统提示词模板与版本信息",
    },
    {
        "code": "btn_prompts_write",
        "parent_code": "menu_prompts",
        "name": "管理 Prompt 模板",
        "node_type": "button",
        "route_type": "builtin",
        "component_key": "",
        "perm_code": "prompts:write",
        "icon": "",
        "sort_order": 10,
        "description": "新建/编辑/启停/删除系统提示词模板",
    },
    # 3. 应用与调试
    {
        "code": "dir_apps",
        "parent_code": None,
        "name": "应用与调试",
        "node_type": "directory",
        "route_type": "builtin",
        "component_key": "",
        "perm_code": "",
        "icon": "terminal",
        "sort_order": 30,
        "description": "业务应用接入管理、模型白名单授权与在线调试台",
    },
    {
        "code": "menu_apps",
        "parent_code": "dir_apps",
        "name": "应用管理",
        "node_type": "menu",
        "route_type": "builtin",
        "component_key": "keys",
        "perm_code": "apps:read",
        "icon": "key",
        "sort_order": 10,
        "description": "查看接入应用列表与预算消耗（受数据范围约束）",
    },
    {
        "code": "btn_apps_write",
        "parent_code": "menu_apps",
        "name": "管理应用与密钥",
        "node_type": "button",
        "route_type": "builtin",
        "component_key": "",
        "perm_code": "apps:write",
        "icon": "",
        "sort_order": 10,
        "description": "创建/编辑/停用应用并重置 App Key",
    },
    {
        "code": "btn_apps_grant",
        "parent_code": "menu_apps",
        "name": "配置模型授权与限流",
        "node_type": "button",
        "route_type": "builtin",
        "component_key": "",
        "perm_code": "apps:grant",
        "icon": "",
        "sort_order": 20,
        "description": "修改应用的模型白名单及单模型 RPM/TPM 限流",
    },
    {
        "code": "menu_tester",
        "parent_code": "dir_apps",
        "name": "在线调试",
        "node_type": "menu",
        "route_type": "builtin",
        "component_key": "tester",
        "perm_code": "tester:use",
        "icon": "play",
        "sort_order": 20,
        "description": "在在线调试台及多模型 Arena 对比中发起测试调用",
    },
    # 4. 观测与总览（默认置顶作为日常运维第一入口）
    {
        "code": "dir_observability",
        "parent_code": None,
        "name": "观测与总览",
        "node_type": "directory",
        "route_type": "builtin",
        "component_key": "",
        "perm_code": "",
        "icon": "activity",
        "sort_order": 5,
        "description": "调用趋势大盘、成本对账单、实时告警与调用审计日志",
    },
    {
        "code": "menu_overview",
        "parent_code": "dir_observability",
        "name": "监控大盘",
        "node_type": "menu",
        "route_type": "builtin",
        "component_key": "overview",
        "perm_code": "overview:read",
        "icon": "bar-chart",
        "sort_order": 10,
        "description": "查看请求趋势、模型分布与预算监控图表",
    },
    {
        "code": "btn_billing_export",
        "parent_code": "menu_overview",
        "name": "导出成本对账单",
        "node_type": "button",
        "route_type": "builtin",
        "component_key": "",
        "perm_code": "billing:export",
        "icon": "",
        "sort_order": 10,
        "description": "导出 Excel 兼容 CSV 费用对账明细",
    },
    {
        "code": "btn_alerts_write",
        "parent_code": "menu_overview",
        "name": "管理 Webhook 告警",
        "node_type": "button",
        "route_type": "builtin",
        "component_key": "",
        "perm_code": "alerts:write",
        "icon": "",
        "sort_order": 20,
        "description": "新增/编辑/测试/删除飞书、钉钉、企微告警通道",
    },
    {
        "code": "menu_logs",
        "parent_code": "dir_observability",
        "name": "审计日志",
        "node_type": "menu",
        "route_type": "builtin",
        "component_key": "logs",
        "perm_code": "logs:read",
        "icon": "list",
        "sort_order": 20,
        "description": "查看代理调用记录与策略链路详情（受数据范围约束）",
    },
    # 5. 系统管理
    {
        "code": "dir_system",
        "parent_code": None,
        "name": "系统管理",
        "node_type": "directory",
        "route_type": "builtin",
        "component_key": "",
        "perm_code": "",
        "icon": "lock",
        "sort_order": 50,
        "description": "成员管理、自定义角色、动态菜单与管理操作审计",
    },
    {
        "code": "menu_rbac",
        "parent_code": "dir_system",
        "name": "权限中心",
        "node_type": "menu",
        "route_type": "builtin",
        "component_key": "rbac",
        "perm_code": "rbac:manage",
        "icon": "users",
        "sort_order": 10,
        "description": "新增/编辑成员、配置角色权限矩阵、菜单资源与数据范围",
    },
    {
        "code": "btn_admin_audit_read",
        "parent_code": "menu_rbac",
        "name": "查看管理操作审计",
        "node_type": "button",
        "route_type": "builtin",
        "component_key": "",
        "perm_code": "admin_audit:read",
        "icon": "",
        "sort_order": 10,
        "description": "查看管理员配置变更的历史操作审计记录",
    },
]


def expand_permissions(raw_perms: list[str], extra_valid_codes: set[str] | list[str] | None = None) -> list[str]:
    valid = set(ALL_PERMISSION_CODES)
    if extra_valid_codes:
        valid.update(c for c in extra_valid_codes if c)
    if "*" in raw_perms:
        # Preserve canonical order first, then sorted custom codes
        custom = sorted(valid - set(ALL_PERMISSION_CODES))
        return list(ALL_PERMISSION_CODES) + custom
    seen: set[str] = set()
    out: list[str] = []
    for p in raw_perms:
        if p in valid and p not in seen:
            seen.add(p)
            out.append(p)
    return out


def serialize_menu_row(m: Any) -> dict[str, Any]:
    return {
        "id": m.id,
        "parent_id": m.parent_id,
        "code": m.code,
        "name": m.name,
        "node_type": m.node_type,
        "route_type": m.route_type or "builtin",
        "component_key": m.component_key or "",
        "external_url": m.external_url or "",
        "perm_code": m.perm_code or "",
        "icon": m.icon or "",
        "sort_order": int(m.sort_order or 0),
        "visible": bool(m.visible),
        "enabled": bool(m.enabled),
        "is_system": bool(m.is_system),
        "description": m.description or "",
        "children": [],
    }


def build_menu_tree(rows: list[Any]) -> list[dict[str, Any]]:
    ordered = sorted(rows, key=lambda x: (int(x.sort_order or 0), x.id))
    row_map = {r.id: r for r in ordered}
    nodes = {r.id: serialize_menu_row(r) for r in ordered}
    roots: list[dict[str, Any]] = []

    def _creates_cycle(node_id: int, parent_id: int) -> bool:
        seen = {node_id}
        cur: int | None = parent_id
        while cur is not None:
            if cur in seen:
                return True
            seen.add(cur)
            p_row = row_map.get(cur)
            cur = p_row.parent_id if p_row is not None else None
        return False

    for r in ordered:
        node = nodes[r.id]
        pid = r.parent_id
        if pid is not None and pid in nodes and pid != r.id and not _creates_cycle(r.id, pid):
            nodes[pid]["children"].append(node)
        else:
            roots.append(node)
    return roots


def build_user_sidebar_tree(
    rows: list[Any],
    user_perms: set[str] | list[str],
    *,
    is_super_admin: bool = False,
) -> list[dict[str, Any]]:
    """Build visible & authorized Directory -> Menu tree for the current user's sidebar."""
    perm_set = set(user_perms)
    ordered = sorted(rows, key=lambda x: (int(x.sort_order or 0), x.id))
    row_map = {r.id: r for r in ordered}

    def _creates_cycle(node_id: int, parent_id: int) -> bool:
        seen = {node_id}
        cur: int | None = parent_id
        while cur is not None:
            if cur in seen:
                return True
            seen.add(cur)
            p_row = row_map.get(cur)
            cur = p_row.parent_id if p_row is not None else None
        return False

    by_parent: dict[int | None, list[Any]] = {}
    for r in ordered:
        eff_parent = (
            r.parent_id
            if (
                r.parent_id is not None
                and r.parent_id in row_map
                and r.parent_id != r.id
                and not _creates_cycle(r.id, r.parent_id)
            )
            else None
        )
        by_parent.setdefault(eff_parent, []).append(r)

    def _menu_allowed(menu_row: Any) -> bool:
        if not menu_row.enabled or not menu_row.visible:
            return False
        if is_super_admin or "*" in perm_set:
            return True
        if not menu_row.perm_code:
            return True
        if menu_row.perm_code in perm_set:
            return True
        # Also allow entering a menu page if the user holds any enabled child button permission
        for child in by_parent.get(menu_row.id, []):
            if child.node_type == "button" and child.enabled and child.perm_code and child.perm_code in perm_set:
                return True
        return False

    def _collect_dir_menus(dir_id: int, visited: set[int]) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for c in by_parent.get(dir_id, []):
            if c.id in visited:
                continue
            visited.add(c.id)
            if c.node_type == "menu" and _menu_allowed(c):
                out.append(serialize_menu_row(c))
            elif c.node_type == "directory" and c.enabled and c.visible:
                out.extend(_collect_dir_menus(c.id, visited))
        return out

    groups: list[dict[str, Any]] = []
    orphan_menus: list[dict[str, Any]] = []

    for r in by_parent.get(None, []):
        if r.node_type == "directory":
            if not r.enabled or not r.visible:
                continue
            child_menus = _collect_dir_menus(r.id, {r.id})
            if child_menus:
                d_node = serialize_menu_row(r)
                d_node["children"] = child_menus
                groups.append(d_node)
        elif r.node_type == "menu" and _menu_allowed(r):
            orphan_menus.append(serialize_menu_row(r))

    if orphan_menus:
        groups.append(
            {
                "id": 0,
                "parent_id": None,
                "code": "__root_menus__",
                "name": "扩展菜单",
                "node_type": "directory",
                "route_type": "builtin",
                "component_key": "",
                "external_url": "",
                "perm_code": "",
                "icon": "grid",
                "sort_order": 999,
                "visible": True,
                "enabled": True,
                "is_system": True,
                "description": "",
                "children": orphan_menus,
            }
        )
    return groups
