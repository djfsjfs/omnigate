from __future__ import annotations

from typing import Any

from app.core.plugin_engine import BasePlugin, PluginContext


class SmartRouterPlugin(BasePlugin):
    name = "smart_router"
    title = "智能语义路由（高低配模型自动分流）"
    file_path = "app/plugins/smart_router.py"
    description = "当请求指定逻辑模型 auto-route 时，自动根据问题长度、多模态/工具调用及复杂关键词动态分流至快模型或旗舰模型，兼顾效果与成本。"
    default_priority = 15
    phase = "pre"
    default_fail_mode = "open"
    default_enabled = True
    hooks = ["before_request"]
    default_error_code = "smart_router_error"
    default_error_message = "智能路由决策异常（默认自动放行）"
    default_config = {
        "trigger_model": "auto-route",
        "simple_model": "chat-fast",
        "complex_model": "chat-smart",
        "length_threshold": 180,
        "route_tools_to_complex": True,
        "route_thinking_to_complex": True,
        "complex_keywords": [
            "代码",
            "架构",
            "算法",
            "优化",
            "分析",
            "对比",
            "推理",
            "证明",
            "设计",
            "sql",
            "python",
            "debug",
            "refactor",
            "traceback",
        ],
    }
    config_schema = [
        {
            "key": "trigger_model",
            "label": "触发智能路由的虚拟模型名",
            "type": "string",
            "description": "当业务方请求此模型名（默认 auto-route）时触发自动分级路由，其他具体模型名保持原样。",
        },
        {
            "key": "simple_model",
            "label": "简单任务目标模型（低成本/极速）",
            "type": "string",
            "description": "短文本、常规问答等简单任务自动转发到的对外模型名。",
        },
        {
            "key": "complex_model",
            "label": "复杂任务目标模型（旗舰/强推理）",
            "type": "string",
            "description": "长上下文、编码、多模态、工具调用或深度思考任务自动转发到的对外模型名。",
        },
        {
            "key": "length_threshold",
            "label": "复杂文本长度阈值",
            "type": "integer",
            "unit": "字符",
            "min": 20,
            "max": 10000,
            "step": 20,
            "description": "输入消息总字符数超过该阈值时自动升级至复杂模型。",
        },
        {
            "key": "route_tools_to_complex",
            "label": "Tool Calling 自动走复杂模型",
            "type": "boolean",
            "description": "开启后，携带 tools 工具定义的 Agent 请求自动路由至旗舰模型以保障函数调用准确率。",
        },
        {
            "key": "route_thinking_to_complex",
            "label": "深度思考自动走复杂模型",
            "type": "boolean",
            "description": "开启后，携带 enable_thinking / thinking / reasoning_effort 的请求自动路由至旗舰模型。",
        },
        {
            "key": "complex_keywords",
            "label": "复杂意图关键词（每行一个）",
            "type": "string_list",
            "description": "提问包含任意关键词时自动升级到复杂任务目标模型（不区分大小写）。",
        },
    ]

    @staticmethod
    def _inspect_messages(messages: list[dict[str, Any]]) -> tuple[str, bool]:
        parts: list[str] = []
        has_media = False
        for msg in messages:
            content = msg.get("content")
            if isinstance(content, str):
                parts.append(content)
            elif isinstance(content, list):
                for item in content:
                    if not isinstance(item, dict):
                        continue
                    if item.get("type") == "text" and isinstance(item.get("text"), str):
                        parts.append(item["text"])
                    elif item.get("type") in {"image_url", "image", "video_url", "input_audio"}:
                        has_media = True
        return "\n".join(parts), has_media

    async def before_request(self, ctx: PluginContext, config: dict[str, Any]) -> str | None:
        trigger_model = str(config.get("trigger_model") or "auto-route").strip()
        if not trigger_model or ctx.logical_model != trigger_model:
            return None

        simple_model = str(config.get("simple_model") or "chat-fast").strip()
        complex_model = str(config.get("complex_model") or "chat-smart").strip()
        length_threshold = int(config.get("length_threshold", 180) or 180)
        route_tools = bool(config.get("route_tools_to_complex", True))
        route_thinking = bool(config.get("route_thinking_to_complex", True))
        keywords = [str(k).strip().lower() for k in (config.get("complex_keywords") or []) if str(k).strip()]

        full_text, has_media = self._inspect_messages(ctx.messages)
        lower_text = full_text.lower()

        reasons: list[str] = []
        if has_media:
            reasons.append("包含多模态媒体")
        if route_tools and ctx.extra_params.get("tools"):
            reasons.append("携带 Tool Calling")
        if route_thinking and (
            ctx.extra_params.get("enable_thinking")
            or ctx.extra_params.get("thinking")
            or ctx.extra_params.get("reasoning_effort")
        ):
            reasons.append("开启深度思考")
        if len(full_text) >= length_threshold:
            reasons.append(f"长度 {len(full_text)}≥{length_threshold}")
        if not reasons:
            hit_kw = next((kw for kw in keywords if kw in lower_text), None)
            if hit_kw:
                reasons.append(f"命中复杂词「{hit_kw}」")

        if reasons:
            target = complex_model
            tier = "complex"
            reason_desc = "、".join(reasons)
        else:
            target = simple_model
            tier = "simple"
            reason_desc = f"短文本常规问答（{len(full_text)} 字符）"

        ctx.logical_model = target
        ctx.add_tag(f"smart_route:{tier}")

        # Sync per-model grant limit if app has specific grant on resolved model
        if ctx.key_record is not None:
            grants = list(getattr(ctx.key_record, "model_grants", None) or [])
            matched = next((g for g in grants if g.enabled and g.model_name == target), None)
            if matched is not None:
                ctx.model_grant = matched

        return f"智能分流：{trigger_model} → {target}（{reason_desc}）"
