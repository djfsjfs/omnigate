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
            "apps:grant",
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


def expand_permissions(raw_perms: list[str]) -> list[str]:
    if "*" in raw_perms:
        return list(ALL_PERMISSION_CODES)
    valid = set(ALL_PERMISSION_CODES)
    return [p for p in raw_perms if p in valid]
