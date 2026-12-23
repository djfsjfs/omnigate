from __future__ import annotations

from typing import Any

from sqlalchemy import select

from app.core.plugin_engine import BasePlugin, PluginBlockError, PluginContext
from app.core.upstream import estimate_tokens
from app.db.models import ProviderModel


class ContextGuardPlugin(BasePlugin):
    name = "context_guard"
    title = "上下文窗口保护与历史裁剪"
    file_path = "app/plugins/context_guard.py"
    description = "发往上游前预估多轮对话 Token 规模：超限时可选择直接拦截，或自动保留 System 提示与最近对话轮次裁剪早期历史，避免昂贵的上游 400 报错。"
    default_priority = 22
    phase = "pre"
    default_fail_mode = "closed"
    default_enabled = False
    hooks = ["before_request"]
    default_error_code = "context_window_exceeded"
    default_error_message = "输入上下文长度超出允许窗口，请精简历史消息后重试"
    default_config = {
        "max_input_tokens": 0,
        "action": "truncate",
        "keep_min_recent_messages": 2,
    }
    config_schema = [
        {
            "key": "max_input_tokens",
            "label": "最大输入 Token 上限（0 表示自动读取模型规格）",
            "type": "integer",
            "unit": "tokens",
            "min": 0,
            "max": 2000000,
            "step": 1024,
            "description": "设为 0 时自动使用目标模型配置的 max_input_tokens / context_length；大于 0 时按此硬上限执行保护。",
        },
        {
            "key": "action",
            "label": "超限处理策略",
            "type": "select",
            "options": [
                {"value": "truncate", "label": "智能裁剪早期历史（保留 System + 最近轮次）"},
                {"value": "reject", "label": "直接 400 拦截拒绝"},
            ],
            "description": "智能裁剪可保障多轮 AI Agent 不中断，拒绝模式适用于严格合规或成本封顶场景。",
        },
        {
            "key": "keep_min_recent_messages",
            "label": "裁剪时最少保留最近消息数",
            "type": "integer",
            "unit": "条",
            "min": 1,
            "max": 20,
            "step": 1,
            "description": "裁剪早期对话时，至少保留末尾 N 条非 System 消息以确保当前提问完整。",
        },
    ]

    async def _resolve_token_limit(self, ctx: PluginContext, config: dict[str, Any]) -> int:
        configured = int(config.get("max_input_tokens", 0) or 0)
        if configured > 0:
            return configured
        if ctx.db is not None:
            row = (
                await ctx.db.execute(
                    select(ProviderModel)
                    .where(ProviderModel.model_name == ctx.logical_model, ProviderModel.enabled.is_(True))
                    .order_by(ProviderModel.priority, ProviderModel.id)
                    .limit(1)
                )
            ).scalar_one_or_none()
            if row is not None:
                return int(row.max_input_tokens or row.context_length or 128000)
        return 128000

    async def before_request(self, ctx: PluginContext, config: dict[str, Any]) -> str | None:
        if not ctx.messages:
            return None
        limit = await self._resolve_token_limit(ctx, config)
        msg_tokens = [estimate_tokens(m.get("content")) + 4 for m in ctx.messages]
        total_est = sum(msg_tokens)
        if total_est <= limit:
            return f"上下文校验通过（预估 {total_est} / 上限 {limit} tok）"

        action = str(config.get("action") or "truncate").strip().lower()
        if action == "reject":
            raise PluginBlockError(
                400,
                "context_window_exceeded",
                f"输入上下文预估 {total_est} tokens，超过上限 {limit} tokens",
                self.name,
            )

        # Smart truncate: preserve system messages + keep as many recent turns as fit in budget
        keep_min = max(1, int(config.get("keep_min_recent_messages", 2) or 1))
        sys_msgs: list[tuple[dict[str, Any], int]] = []
        non_sys: list[tuple[dict[str, Any], int]] = []
        for m, tok in zip(ctx.messages, msg_tokens):
            if m.get("role") == "system":
                sys_msgs.append((m, tok))
            else:
                non_sys.append((m, tok))

        sys_cost = sum(t for _, t in sys_msgs)
        kept_recent: list[tuple[dict[str, Any], int]] = []
        running = sys_cost

        for item in reversed(non_sys):
            msg, tok = item
            if len(kept_recent) < keep_min or running + tok <= limit:
                kept_recent.append(item)
                running += tok
            else:
                break

        kept_recent.reverse()
        dropped = len(non_sys) - len(kept_recent)
        if dropped > 0:
            ctx.messages = [m for m, _ in sys_msgs] + [m for m, _ in kept_recent]
            saved = max(0, total_est - running)
            ctx.add_tag("trimmed")
            return f"触发上下文裁剪：移除早期 {dropped} 条历史消息，节省约 {saved} tok（保留 {running}/{limit} tok）"

        return f"上下文已尽量保留最近 {len(kept_recent)} 条消息（预估 {running} tok）"
