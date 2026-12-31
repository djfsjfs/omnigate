from __future__ import annotations

from typing import Any

from app.core.plugin_engine import BasePlugin, PluginBlockError, PluginContext


class ComplianceKeywordGuardPlugin(BasePlugin):
    """
    示例外部扩展插件：放入 plugins_ext/ 目录即可被 OmniGate 自动发现与热重载。
    支持企业自定义合规词拦截或仅打标告警，并与「策略中心」可视化表单和自定义错误码无缝联动。
    """

    name = "compliance_keyword_guard"
    title = "业务合规词拦截（外部扩展）"
    file_path = "plugins_ext/compliance_keyword_guard.py"
    description = "位于 plugins_ext/ 的动态热插拔扩展插件，可配置企业敏感业务词拦截或告警，无需修改核心源码。"
    default_priority = 28
    phase = "pre"
    default_fail_mode = "closed"
    default_enabled = False
    hooks = ["before_request"]
    default_error_code = "compliance_policy_blocked"
    default_error_message = "请求命中企业业务合规词策略，已被扩展安全插件拦截"
    default_config = {
        "action": "block",
        "case_sensitive": False,
        "keywords": ["内部财务底稿", "绝密架构图", "绕过风控审批"],
    }
    config_schema = [
        {
            "key": "action",
            "label": "命中后的处置动作",
            "type": "select",
            "description": "拦截模式将直接返回 400 并阻断上游调用；仅告警模式会放行并在审计日志中打标。",
            "options": [
                {"value": "block", "label": "立即拦截（返回 400）"},
                {"value": "warn", "label": "放行并记录合规告警"},
            ],
        },
        {
            "key": "case_sensitive",
            "label": "区分英文大小写",
            "type": "boolean",
            "description": "开启后英文关键词将按精确大小写匹配。",
        },
        {
            "key": "keywords",
            "label": "合规敏感词列表（每行一个）",
            "type": "string_list",
            "description": "请求消息（含多模态文本片段）命中任意关键词即触发合规策略。",
        },
    ]

    @staticmethod
    def _extract_text(messages: list[dict[str, Any]]) -> tuple[str, str]:
        parts: list[str] = []
        for msg in messages:
            content = msg.get("content")
            if isinstance(content, str):
                parts.append(content)
            elif isinstance(content, list):
                for item in content:
                    if isinstance(item, dict) and item.get("type") in {"text", "input_text"}:
                        txt = item.get("text")
                        if isinstance(txt, str):
                            parts.append(txt)
            tool_calls = msg.get("tool_calls")
            if isinstance(tool_calls, list):
                for tc in tool_calls:
                    if isinstance(tc, dict):
                        fn = tc.get("function")
                        if isinstance(fn, dict) and isinstance(fn.get("arguments"), str):
                            parts.append(fn["arguments"])
            fn_call = msg.get("function_call")
            if isinstance(fn_call, dict) and isinstance(fn_call.get("arguments"), str):
                parts.append(fn_call["arguments"])
        return "\n".join(parts), "".join(parts)

    async def before_request(self, ctx: PluginContext, config: dict[str, Any]) -> str | None:
        raw_keywords = (
            config["keywords"]
            if ("keywords" in config and config["keywords"] is not None)
            else self.default_config["keywords"]
        )
        if isinstance(raw_keywords, str):
            raw_keywords = [raw_keywords]
        keywords = [str(k).strip() for k in raw_keywords if str(k).strip()]
        if not keywords:
            return "未配置合规敏感词，跳过检查"

        text, compact_text = self._extract_text(ctx.original_messages or ctx.messages)
        case_sensitive = bool(config.get("case_sensitive", False))
        haystack = text if case_sensitive else text.lower()
        compact_haystack = compact_text if case_sensitive else compact_text.lower()

        matched: list[str] = []
        for kw in keywords:
            needle = kw if case_sensitive else kw.lower()
            if needle in haystack or needle in compact_haystack:
                matched.append(kw)

        if not matched:
            return f"合规词校验通过（检查 {len(keywords)} 条规则）"

        ctx.add_tag("compliance_hit")
        action = str(config.get("action", "block"))
        if action == "warn":
            return f"命中合规词 {', '.join(matched)}（告警放行）"

        ctx.add_tag("blocked")
        raise PluginBlockError(
            status_code=400,
            error_code=self.default_error_code,
            message=f"命中企业合规敏感词（{', '.join(matched)}），请求已拦截",
            plugin_name=self.name,
        )
