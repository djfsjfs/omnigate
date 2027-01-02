from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import desc, select

from app.core.plugin_engine import BasePlugin, PluginContext
from app.db.models import PromptTemplate


class PromptInjectPlugin(BasePlugin):
    name = "prompt_inject"
    title = "Prompt 模板动态注入（Prompt Hub）"
    file_path = "app/plugins/prompt_inject.py"
    description = "自动匹配「Prompt 模板中心」中已启用的系统提示词模板（按 应用 > 模型 > 全局 优先级），支持变量渲染与前置/替换/追加注入，业务代码免发版热更新。"
    default_priority = 18
    phase = "pre"
    stage = "rate_guard"
    default_fail_mode = "open"
    default_enabled = True
    hooks = ["before_request"]
    default_error_code = "prompt_inject_error"
    default_error_message = "Prompt 模板注入异常（默认自动放行）"
    default_config = {
        "allow_override_existing_system": True,
    }
    config_schema = [
        {
            "key": "allow_override_existing_system",
            "label": "允许覆盖或拼接已有 System Prompt",
            "type": "boolean",
            "description": "关闭后，若客户端请求本身已携带 system 消息，则跳过模板注入以免冲突。",
        },
    ]

    @staticmethod
    def _render_template(raw: str, ctx: PluginContext) -> str:
        from datetime import timedelta, timezone
        from app.config import settings

        app_name = ctx.key_record.name if ctx.key_record else "未知应用"
        tz = timezone(timedelta(hours=int(settings.omnigate_timezone_offset_hours)))
        today = datetime.now(tz).strftime("%Y-%m-%d")
        return (
            raw.replace("{{app_name}}", app_name)
            .replace("{{model}}", ctx.logical_model)
            .replace("{{date}}", today)
        )

    async def before_request(self, ctx: PluginContext, config: dict[str, Any]) -> str | None:
        if ctx.db is None or ctx.extra_params.get("_skip_prompt_inject"):
            return None

        scopes = ["global", f"model:{ctx.logical_model}"]
        if ctx.key_record is not None:
            scopes.append(f"app:{ctx.key_record.id}")

        rows = (
            await ctx.db.execute(
                select(PromptTemplate)
                .where(PromptTemplate.enabled.is_(True), PromptTemplate.target_scope.in_(scopes))
                .order_by(desc(PromptTemplate.id))
            )
        ).scalars().all()
        if not rows:
            return None

        # Priority: app:<id> > model:<logical_model> > global
        scope_rank: dict[str, int] = {
            f"model:{ctx.logical_model}": 2,
            "global": 1,
        }
        if ctx.key_record is not None:
            scope_rank[f"app:{ctx.key_record.id}"] = 3
        chosen = max(rows, key=lambda r: (scope_rank.get(r.target_scope, 0), r.id))

        rendered = self._render_template(chosen.content, ctx).strip()
        if not rendered:
            return None

        sys_roles = {"system", "developer"}
        existing_sys_idx = next((i for i, m in enumerate(ctx.messages) if m.get("role") in sys_roles), None)
        allow_existing = bool(config.get("allow_override_existing_system", True))

        if existing_sys_idx is not None and not allow_existing:
            return f"跳过模板「{chosen.name} v{chosen.version}」（请求已自带 System Prompt）"

        mode = (chosen.inject_mode or "prepend").lower()
        if existing_sys_idx is None:
            ctx.messages.insert(0, {"role": "system", "content": rendered})
        elif mode == "replace":
            # Replace and remove any extra client system/developer prompts to enforce enterprise lockdown
            ctx.messages = [m for m in ctx.messages if m.get("role") not in sys_roles]
            ctx.messages.insert(0, {"role": "system", "content": rendered})
        else:
            raw_existing = ctx.messages[existing_sys_idx].get("content")
            if isinstance(raw_existing, list):
                part = {"type": "text", "text": rendered}
                if mode == "append":
                    ctx.messages[existing_sys_idx]["content"] = [*raw_existing, part]
                else:
                    ctx.messages[existing_sys_idx]["content"] = [part, *raw_existing]
            else:
                existing_content = str(raw_existing or "")
                if mode == "append":
                    ctx.messages[existing_sys_idx]["content"] = (existing_content + "\n\n" + rendered).strip()
                else:
                    ctx.messages[existing_sys_idx]["content"] = (rendered + "\n\n" + existing_content).strip()

        ctx.add_tag("prompt_hub")
        return f"已注入 Prompt 模板「{chosen.name} v{chosen.version}」（作用域 {chosen.target_scope} · {mode}）"
