from __future__ import annotations

import re
from typing import Any

from app.core.plugin_engine import BasePlugin, PluginContext

PHONE_RE = re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)")
EMAIL_RE = re.compile(r"[\w.\-+]+@[\w\-]+\.[\w.\-]+")
IDCARD_RE = re.compile(r"(?<!\d)\d{17}[\dXx](?!\d)")
SECRET_RE = re.compile(r"\bsk-[A-Za-z0-9_\-]{12,}\b")


class PiiGuardPlugin(BasePlugin):
    name = "pii_guard"
    title = "隐私敏感信息脱敏与还原"
    file_path = "app/plugins/pii_guard.py"
    description = "发往上游模型前自动识别手机号、邮箱、身份证、密钥并打码为 [PHONE_1] 等占位符，返回时可自动还原。"
    default_priority = 30
    phase = "pre"
    default_fail_mode = "closed"
    default_enabled = True
    hooks = ["before_request", "on_stream_chunk"]
    default_error_code = "pii_guard_error"
    default_error_message = "隐私脱敏策略处理异常，请求已安全阻断"
    default_config = {
        "mask_phone": True,
        "mask_email": True,
        "mask_idcard": True,
        "mask_secret": True,
        "restore_on_output": True,
    }
    config_schema = [
        {
            "key": "mask_phone",
            "label": "手机号脱敏",
            "type": "boolean",
            "description": "发往上游前识别 11 位手机号并替换为 [PHONE_N]。",
        },
        {
            "key": "mask_email",
            "label": "电子邮箱脱敏",
            "type": "boolean",
            "description": "发往上游前识别邮箱地址并替换为 [EMAIL_N]。",
        },
        {
            "key": "mask_idcard",
            "label": "身份证号脱敏",
            "type": "boolean",
            "description": "发往上游前识别 18 位身份证号并替换为 [ID_CARD_N]。",
        },
        {
            "key": "mask_secret",
            "label": "API 密钥脱敏",
            "type": "boolean",
            "description": "发往上游前识别 sk- 开头密钥并替换为 [SECRET_N]。",
        },
        {
            "key": "restore_on_output",
            "label": "响应自动还原",
            "type": "boolean",
            "description": "流式返回给调用方时，自动将占位符还原为原始敏感文本。",
        },
    ]

    async def before_request(self, ctx: PluginContext, config: dict[str, Any]) -> str | None:
        counters = {"PHONE": 0, "EMAIL": 0, "ID_CARD": 0, "SECRET": 0}
        reverse_lookup: dict[str, str] = {}

        def make_replacer(label: str):
            def _replace(match: re.Match[str]) -> str:
                raw = match.group(0)
                if raw in reverse_lookup:
                    return reverse_lookup[raw]
                counters[label] += 1
                placeholder = f"[{label}_{counters[label]}]"
                reverse_lookup[raw] = placeholder
                ctx.pii_map[placeholder] = raw
                return placeholder

            return _replace

        rules: list[tuple[str, re.Pattern[str], str]] = [
            ("mask_phone", PHONE_RE, "PHONE"),
            ("mask_email", EMAIL_RE, "EMAIL"),
            ("mask_idcard", IDCARD_RE, "ID_CARD"),
            ("mask_secret", SECRET_RE, "SECRET"),
        ]

        def _mask_text(raw_text: str) -> str:
            t = raw_text
            for cfg_key, pattern, label in rules:
                if config.get(cfg_key, True):
                    t = pattern.sub(make_replacer(label), t)
            return t

        for msg in ctx.messages:
            content = msg.get("content")
            if isinstance(content, str) and content:
                msg["content"] = _mask_text(content)
            elif isinstance(content, list):
                for part in content:
                    if isinstance(part, dict) and part.get("type") == "text" and isinstance(part.get("text"), str):
                        part["text"] = _mask_text(part["text"])

        if ctx.pii_map:
            ctx.pii_hit = True
            ctx.add_tag("pii")
            return f"隐私脱敏命中：已打码 {len(ctx.pii_map)} 处敏感信息（{', '.join(ctx.pii_map.keys())}）"
        return "隐私检查通过：未检测到敏感信息，原文放行"

    def on_stream_chunk(self, ctx: PluginContext, chunk_text: str, config: dict[str, Any]) -> str:
        if not ctx.pii_map or not config.get("restore_on_output", True):
            return chunk_text
        restored = chunk_text
        for placeholder, original in ctx.pii_map.items():
            restored = restored.replace(placeholder, original)
        return restored
