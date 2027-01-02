from __future__ import annotations

import re
from typing import Any

from app.core.plugin_engine import BasePlugin, PluginContext

PHONE_RE = re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)")
EMAIL_RE = re.compile(
    r"(?<![A-Za-z0-9._%+\-])[A-Za-z0-9._%+\-]+@(?:[A-Za-z0-9\-]+\.)+[A-Za-z]{2,}(?![A-Za-z0-9])"
)
IDCARD_RE = re.compile(r"(?<!\d)\d{17}[\dXx](?!\d)")
SECRET_RE = re.compile(
    r"(?<![A-Za-z0-9_\-])(?:sk-(?:proj-|ant-|omni-)?[A-Za-z0-9_\-]{12,}|AKIA[0-9A-Z]{16}|LTAI[0-9A-Za-z]{16,24}|AKID[0-9A-Za-z]{20,36}|ghp_[A-Za-z0-9]{20,}|glpat-[A-Za-z0-9_\-]{18,})(?![A-Za-z0-9_\-])"
)


_EXISTING_PH_RE = re.compile(r"\[(PHONE|EMAIL|ID_CARD|SECRET)_(\d+)\]")


class PiiGuardPlugin(BasePlugin):
    name = "pii_guard"
    title = "隐私敏感信息脱敏与还原"
    file_path = "app/plugins/pii_guard.py"
    description = "发往上游模型前自动识别手机号、邮箱、身份证、密钥并打码为 [PHONE_1] 等占位符，返回时可自动还原。"
    default_priority = 30
    phase = "pre"
    stage = "rate_guard"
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
        existing_placeholders: set[str] = set()

        def _scan_existing_placeholders(text: str) -> None:
            for m in _EXISTING_PH_RE.finditer(text):
                existing_placeholders.add(m.group(0))

        for msg in ctx.messages:
            content = msg.get("content")
            if isinstance(content, str) and "[" in content:
                _scan_existing_placeholders(content)
            elif isinstance(content, list):
                for part in content:
                    if isinstance(part, dict) and isinstance(part.get("text"), str) and "[" in part["text"]:
                        _scan_existing_placeholders(part["text"])
            tool_calls = msg.get("tool_calls")
            if isinstance(tool_calls, list):
                for tc in tool_calls:
                    if isinstance(tc, dict):
                        fn = tc.get("function")
                        if isinstance(fn, dict) and isinstance(fn.get("arguments"), str) and "[" in fn["arguments"]:
                            _scan_existing_placeholders(fn["arguments"])

        def make_replacer(label: str):
            def _replace(match: re.Match[str]) -> str:
                raw = match.group(0)
                if raw in reverse_lookup:
                    return reverse_lookup[raw]
                while True:
                    counters[label] += 1
                    placeholder = f"[{label}_{counters[label]}]"
                    if placeholder not in existing_placeholders:
                        break
                existing_placeholders.add(placeholder)
                reverse_lookup[raw] = placeholder
                ctx.pii_map[placeholder] = raw
                return placeholder

            return _replace

        rules: list[tuple[str, re.Pattern[str], str]] = [
            ("mask_secret", SECRET_RE, "SECRET"),
            ("mask_email", EMAIL_RE, "EMAIL"),
            ("mask_idcard", IDCARD_RE, "ID_CARD"),
            ("mask_phone", PHONE_RE, "PHONE"),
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
                    if (
                        isinstance(part, dict)
                        and part.get("type") in {"text", "input_text"}
                        and isinstance(part.get("text"), str)
                    ):
                        part["text"] = _mask_text(part["text"])
            tool_calls = msg.get("tool_calls")
            if isinstance(tool_calls, list):
                for tc in tool_calls:
                    if isinstance(tc, dict):
                        fn = tc.get("function")
                        if isinstance(fn, dict) and isinstance(fn.get("arguments"), str) and fn["arguments"]:
                            fn["arguments"] = _mask_text(fn["arguments"])

        if ctx.pii_map:
            ctx.pii_hit = True
            ctx.add_tag("pii")
            return f"隐私脱敏命中：已打码 {len(ctx.pii_map)} 处敏感信息（{', '.join(ctx.pii_map.keys())}）"
        return "隐私检查通过：未检测到敏感信息，原文放行"

    @staticmethod
    def _replace_all(ctx: PluginContext, text: str) -> str:
        restored = text
        for placeholder, original in ctx.pii_map.items():
            restored = restored.replace(placeholder, original)
        return restored

    @staticmethod
    def _trailing_placeholder_prefix_len(text: str, placeholders: list[str]) -> int:
        """
        检测流式 chunk 尾部是否正好截断在某个占位符（如 '[PHO' 之于 '[PHONE_1]'）的半截上，
        返回需要暂存到下一 chunk 的尾部长度，避免跨片边界导致还原失败。
        """
        if not text or "[" not in text:
            return 0
        max_len = max((len(p) for p in placeholders), default=0)
        window = min(len(text), max_len - 1)
        for length in range(window, 0, -1):
            suffix = text[-length:]
            for ph in placeholders:
                if len(ph) > length and ph.startswith(suffix):
                    return length
        return 0

    def on_stream_chunk(self, ctx: PluginContext, chunk_text: str, config: dict[str, Any]) -> str:
        return self.on_stream_chunk_channel(ctx, chunk_text, config, channel="content")

    def on_stream_chunk_channel(
        self,
        ctx: PluginContext,
        chunk_text: str,
        config: dict[str, Any],
        *,
        channel: str = "content",
    ) -> str:
        if not ctx.pii_map or not config.get("restore_on_output", True):
            return chunk_text

        buf = ctx.pii_stream_buffers.get(channel, "") + chunk_text
        buf = self._replace_all(ctx, buf)

        hold_len = self._trailing_placeholder_prefix_len(buf, list(ctx.pii_map.keys()))
        if hold_len > 0:
            ctx.pii_stream_buffers[channel] = buf[-hold_len:]
            return buf[:-hold_len]

        ctx.pii_stream_buffers.pop(channel, None)
        return buf

    def on_stream_flush(self, ctx: PluginContext, config: dict[str, Any], channel: str = "content") -> str:
        remaining = ctx.pii_stream_buffers.pop(channel, "")
        if not remaining:
            return ""
        if not ctx.pii_map or not config.get("restore_on_output", True):
            return remaining
        return self._replace_all(ctx, remaining)
