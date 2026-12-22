from __future__ import annotations

from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import selectinload

from app.core.plugin_engine import BasePlugin, PluginBlockError, PluginContext
from app.db.models import VirtualKey


class AuthQuotaPlugin(BasePlugin):
    name = "auth_quota"
    title = "应用鉴权与预算校验"
    file_path = "app/plugins/auth_quota.py"
    description = "校验应用 App Key 合法性、启用状态以及剩余人民币预算，不通过直接 401/402/403 拦截。"
    default_priority = 10
    phase = "pre"
    default_fail_mode = "closed"
    default_enabled = True
    hooks = ["before_request"]
    default_error_code = "invalid_api_key"
    default_error_message = "应用鉴权失败或预算不足，请检查 App Key 状态与剩余额度"
    default_config = {
        "check_budget": True,
        "reject_disabled_key": True,
        "enforce_model_whitelist": True,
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
    ]

    async def before_request(self, ctx: PluginContext, config: dict[str, Any]) -> str | None:
        if not ctx.api_key:
            raise PluginBlockError(401, "missing_api_key", "缺少 Authorization Bearer 虚拟 API Key", self.name)

        if ctx.db is None:
            raise PluginBlockError(500, "db_unavailable", "数据库会话不可用", self.name)

        result = await ctx.db.execute(
            select(VirtualKey)
            .options(selectinload(VirtualKey.model_grants))
            .where(VirtualKey.key_value == ctx.api_key)
        )
        key_rec = result.scalar_one_or_none()
        if key_rec is None:
            raise PluginBlockError(401, "invalid_api_key", "无效的应用 App Key", self.name)

        if config.get("reject_disabled_key", True) and not key_rec.active:
            raise PluginBlockError(401, "key_disabled", f"应用「{key_rec.name}」已被禁用", self.name)

        grants = list(key_rec.model_grants or [])
        matched_grant = next((g for g in grants if g.model_name == ctx.logical_model), None)

        if config.get("enforce_model_whitelist", True):
            access_mode = (getattr(key_rec, "model_access_mode", None) or "all").strip().lower()
            if access_mode == "restricted":
                if matched_grant is None or not matched_grant.enabled:
                    raise PluginBlockError(
                        403,
                        "model_not_allowed",
                        f"应用「{key_rec.name}」未获得模型「{ctx.logical_model}」的访问授权",
                        self.name,
                    )
            else:
                # Backward compatibility: if legacy allowed_models was restricted and no explicit all-mode grant overrides
                allowed = [m.strip() for m in (key_rec.allowed_models or "*").split(",") if m.strip()]
                if allowed and "*" not in allowed and ctx.logical_model not in allowed and not grants:
                    raise PluginBlockError(
                        403,
                        "model_not_allowed",
                        f"应用「{key_rec.name}」未获得模型「{ctx.logical_model}」的访问授权",
                        self.name,
                    )

        remaining = key_rec.budget_cny - key_rec.used_cny
        if config.get("check_budget", True) and remaining <= 0:
            raise PluginBlockError(
                402,
                "budget_exceeded",
                f"应用「{key_rec.name}」预算已耗尽（已用 ¥{key_rec.used_cny:.4f} / 上限 ¥{key_rec.budget_cny:.2f}）",
                self.name,
            )

        ctx.key_record = key_rec
        ctx.model_grant = matched_grant if (matched_grant and matched_grant.enabled) else None
        grant_note = " · 含专属限流" if (
            ctx.model_grant
            and (ctx.model_grant.rpm_limit_override is not None or ctx.model_grant.tpm_limit_override is not None)
        ) else ""
        return f"鉴权通过：{key_rec.name}（剩余预算 ¥{remaining:.2f}{grant_note}）"
