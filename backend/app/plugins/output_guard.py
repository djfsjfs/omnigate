from __future__ import annotations

import re
from typing import Any

from app.core.plugin_engine import BasePlugin, PluginContext

_SECRET_PATTERNS = [
    re.compile(r"\bsk-(?:proj-|ant-|omni-)?[A-Za-z0-9_\-]{20,}\b"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"\bghp_[A-Za-z0-9]{20,}\b"),
    re.compile(r"\bglpat-[A-Za-z0-9_\-]{18,}\b"),
]


class OutputGuardPlugin(BasePlugin):
    name = "output_guard"
    title = "输出内容安全护栏与密钥防泄漏"
    file_path = "app/plugins/output_guard.py"
    description = "对大模型返回内容（含 SSE 流式跨分片）进行实时合规审查，自动打码意外泄露的密钥或自定义敏感词，形成输入+输出双向安全闭环。"
    default_priority = 85
    phase = "post"
    default_fail_mode = "open"
    default_enabled = True
    hooks = ["on_stream_chunk", "after_response"]
    default_error_code = "output_guard_blocked"
    default_error_message = "模型输出触发合规安全护栏，已自动脱敏处理"
    default_config = {
        "redact_secrets": True,
        "forbidden_words": [],
        "replacement": "[内容已合规过滤]",
    }
    config_schema = [
        {
            "key": "redact_secrets",
            "label": "自动拦截输出中的 API 密钥泄漏",
            "type": "boolean",
            "description": "自动识别并打码模型输出中意外出现的 sk- / AKIA / ghp_ / glpat- 等密钥凭据。",
        },
        {
            "key": "forbidden_words",
            "label": "输出敏感词黑名单（每行一个）",
            "type": "string_list",
            "description": "命中后自动替换为下方脱敏文案，支持流式跨分片边界检测。",
        },
        {
            "key": "replacement",
            "label": "敏感词替换占位文案",
            "type": "string",
            "description": "模型输出命中敏感词后展示给用户的替代文本。",
        },
    ]

    def _scrub_text(self, ctx: PluginContext, text: str, config: dict[str, Any]) -> str:
        if not text:
            return text
        out = text
        hit = False
        if config.get("redact_secrets", True):
            for pat in _SECRET_PATTERNS:
                new_out = pat.sub("[REDACTED_SECRET]", out)
                if new_out != out:
                    hit = True
                    out = new_out

        raw_words = config.get("forbidden_words") or []
        replacement = str(config.get("replacement") or "[内容已合规过滤]")
        if isinstance(raw_words, list):
            for w in raw_words:
                word = str(w or "").strip()
                if not word:
                    continue
                if word in out:
                    out = out.replace(word, replacement)
                    hit = True

        if hit:
            ctx.output_guard_hit = True
            ctx.add_tag("output_guard")
        return out

    def _hold_len(self, config: dict[str, Any]) -> int:
        words = config.get("forbidden_words") or []
        max_w = max((len(str(w).strip()) for w in words if str(w).strip()), default=0)
        base = 40 if config.get("redact_secrets", True) else 0
        return max(base, max_w)

    def on_stream_chunk_channel(
        self,
        ctx: PluginContext,
        chunk_text: str,
        config: dict[str, Any],
        *,
        channel: str = "content",
    ) -> str:
        if not chunk_text:
            return ""
        redact_secrets = bool(config.get("redact_secrets", True))
        words = [str(w).strip() for w in (config.get("forbidden_words") or []) if str(w).strip()]
        if not redact_secrets and not words:
            return chunk_text

        buf = ctx.output_guard_buffers.get(channel, "") + chunk_text
        scrubbed = self._scrub_text(ctx, buf, config)
        hold = self._hold_len(config)
        if hold <= 0 or len(scrubbed) <= hold:
            ctx.output_guard_buffers[channel] = scrubbed
            return ""
        emit = scrubbed[:-hold]
        ctx.output_guard_buffers[channel] = scrubbed[-hold:]
        return emit

    def on_stream_chunk(self, ctx: PluginContext, chunk_text: str, config: dict[str, Any]) -> str:
        return self.on_stream_chunk_channel(ctx, chunk_text, config, channel="content")

    def on_stream_flush(self, ctx: PluginContext, config: dict[str, Any], channel: str = "content") -> str:
        tail = ctx.output_guard_buffers.pop(channel, "")
        if not tail:
            return ""
        return self._scrub_text(ctx, tail, config)

    async def after_response(self, ctx: PluginContext, config: dict[str, Any]) -> str | None:
        if ctx.output_guard_hit:
            return "输出安全护栏已拦截并脱敏敏感内容"
        return None
