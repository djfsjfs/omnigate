from __future__ import annotations

from functools import lru_cache
import re
from typing import Any

from app.core.alerts import alert_dispatcher
from app.core.plugin_engine import BasePlugin, PluginContext

_SECRET_PATTERNS = [
    re.compile(r"(?<![A-Za-z0-9_\-])sk-(?:proj-|ant-|omni-)?[A-Za-z0-9_\-]{20,}(?![A-Za-z0-9_\-])"),
    re.compile(r"(?<![A-Za-z0-9])AKIA[0-9A-Z]{16}(?![A-Za-z0-9])"),
    re.compile(r"(?<![A-Za-z0-9])LTAI[0-9A-Za-z]{16,24}(?![A-Za-z0-9])"),  # Aliyun AccessKeyId
    re.compile(r"(?<![A-Za-z0-9])AKID[0-9A-Za-z]{20,36}(?![A-Za-z0-9])"),  # Tencent Cloud SecretId
    re.compile(r"(?<![A-Za-z0-9])ghp_[A-Za-z0-9]{20,}(?![A-Za-z0-9])"),
    re.compile(r"(?<![A-Za-z0-9_\-])glpat-[A-Za-z0-9_\-]{18,}(?![A-Za-z0-9_\-])"),
    re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH |DSA )?PRIVATE KEY-----[\s\S]*?(?:-----END (?:[A-Z ]+ )?PRIVATE KEY-----|$)"),
]
_SECRET_QUICK_HINT_RE = re.compile(r"sk-|AKIA|LTAI|AKID|ghp_|glpat-|PRIVATE KEY")


@lru_cache(maxsize=64)
def _compile_forbidden_words_re(words_key: tuple[str, ...]) -> re.Pattern[str] | None:
    if not words_key:
        return None
    # Sort longest-first so longer sensitive phrases match before shorter substrings
    escaped = [re.escape(w) for w in sorted(words_key, key=len, reverse=True)]
    return re.compile("|".join(escaped))
_PEM_BEGIN_RE = re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH |DSA )?PRIVATE KEY-----")
_PEM_END_RE = re.compile(r"-----END (?:[A-Z ]+ )?PRIVATE KEY-----")
_TRAILING_SECRET_PREFIX_RE = re.compile(
    r"(?:(?<![A-Za-z0-9_\-])(?:sk-(?:proj-|ant-|omni-)?[A-Za-z0-9_\-]*|glpat-[A-Za-z0-9_\-]*)"
    r"|(?<![A-Za-z0-9])(?:AKIA[0-9A-Z]*|LTAI[0-9A-Za-z]*|AKID[0-9A-Za-z]*|ghp_[A-Za-z0-9]*)"
    r"|-{1,5}BEGIN[A-Z \-]*)$"
)


class OutputGuardPlugin(BasePlugin):
    name = "output_guard"
    title = "输出内容安全护栏与密钥防泄漏"
    file_path = "app/plugins/output_guard.py"
    description = "对大模型返回内容（含非流式与 SSE 流式跨分片）进行实时合规审查，自动拦截/打码意外泄露的云厂商 AKSK、私钥、API 密钥或自定义敏感词，形成输入+输出双向安全闭环。"
    default_priority = 85
    phase = "post"
    stage = "stream_filter"
    default_fail_mode = "open"
    default_enabled = True
    hooks = ["on_stream_chunk", "after_response"]
    default_error_code = "output_guard_blocked"
    default_error_message = "模型输出触发合规安全护栏，已自动脱敏或阻断处理"
    default_config = {
        "redact_secrets": True,
        "action": "redact",  # redact | block
        "forbidden_words": [],
        "replacement": "[内容已合规过滤]",
        "block_message": "【安全合规拦截】模型输出包含敏感凭证或违规内容，已被网关安全护栏拦截。",
    }
    config_schema = [
        {
            "key": "redact_secrets",
            "label": "自动拦截输出中的云密钥/私钥/API Key 泄漏",
            "type": "boolean",
            "description": "自动识别模型输出中意外出现的 sk- / AKIA / LTAI / AKID / ghp_ / glpat- / PRIVATE KEY 等凭据。",
        },
        {
            "key": "action",
            "label": "命中违规时的处置动作",
            "type": "select",
            "options": [
                {"value": "redact", "label": "局部打码替换（保留其余正常输出）"},
                {"value": "block", "label": "整段安全拦截（替换为阻断提示）"},
            ],
            "description": "局部打码适合密钥脱敏，整段拦截适合严格合规审查场景。",
        },
        {
            "key": "forbidden_words",
            "label": "输出敏感词黑名单（每行一个）",
            "type": "string_list",
            "description": "命中后按策略打码或拦截，支持流式跨分片边界检测。",
        },
        {
            "key": "replacement",
            "label": "敏感词替换占位文案",
            "type": "string",
            "description": "局部打码模式下用于替换敏感词的文案。",
        },
        {
            "key": "block_message",
            "label": "整段拦截替代提示文案",
            "type": "string",
            "description": "整段安全拦截模式下返回给用户的合规提示。",
        },
    ]

    def _scrub_text(self, ctx: PluginContext, text: str, config: dict[str, Any]) -> str:
        if not text:
            return text
        out = text
        hit_secret = False
        hit_word = False
        if config.get("redact_secrets", True) and _SECRET_QUICK_HINT_RE.search(out):
            for pat in _SECRET_PATTERNS:
                new_out = pat.sub("[REDACTED_SECRET]", out)
                if new_out != out:
                    hit_secret = True
                    out = new_out

        raw_words = config.get("forbidden_words") or []
        replacement = str(config.get("replacement") or "[内容已合规过滤]")
        if isinstance(raw_words, list) and raw_words:
            clean_words = tuple(str(w or "").strip() for w in raw_words if str(w or "").strip())
            words_re = _compile_forbidden_words_re(clean_words)
            if words_re is not None:
                new_out, n_subs = words_re.subn(lambda _m: replacement, out)
                if n_subs > 0:
                    out = new_out
                    hit_word = True

        if hit_secret or hit_word:
            ctx.output_guard_hit = True
            ctx.add_tag("output_guard")
            if hit_secret:
                ctx.add_tag("secret_leak_prevented")
            if str(config.get("action") or "redact").strip().lower() == "block":
                ctx.add_tag("output_blocked")
                return str(
                    config.get("block_message")
                    or "【安全合规拦截】模型输出包含敏感凭证或违规内容，已被网关安全护栏拦截。"
                )
        return out

    def _hold_len(self, config: dict[str, Any]) -> int:
        words = config.get("forbidden_words") or []
        max_w = max((len(str(w).strip()) for w in words if str(w).strip()), default=0)
        base = 48 if config.get("redact_secrets", True) else 0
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
        is_block = str(config.get("action") or "redact").strip().lower() == "block"
        # In streaming block mode, once blocked, suppress all subsequent chunks so raw text never leaks
        if "output_blocked" in ctx.tags and is_block:
            return ""
        redact_secrets = bool(config.get("redact_secrets", True))
        words = [str(w).strip() for w in (config.get("forbidden_words") or []) if str(w).strip()]
        if not redact_secrets and not words:
            return chunk_text

        pem_flag_key = f"__pem__:{channel}"
        buf = ctx.output_guard_buffers.get(channel, "") + chunk_text

        # If currently inside a streaming PEM private key block, suppress until END marker arrives
        if redact_secrets and ctx.output_guard_buffers.get(pem_flag_key) == "1":
            end_m = _PEM_END_RE.search(buf)
            if end_m is None:
                # Keep only a short tail so we can match -----END ... PRIVATE KEY----- across chunks
                ctx.output_guard_buffers[channel] = buf[-64:]
                return ""
            ctx.output_guard_buffers.pop(pem_flag_key, None)
            buf = buf[end_m.end() :]

        # If ANY trailing PEM private key begins without an END marker yet, emit scrubbed prefix + [REDACTED_SECRET] and enter PEM suppression
        if redact_secrets:
            begin_matches = list(_PEM_BEGIN_RE.finditer(buf))
            unclosed_begin = None
            for bm in reversed(begin_matches):
                if _PEM_END_RE.search(buf, bm.end()) is None:
                    unclosed_begin = bm
                else:
                    break
            if unclosed_begin is not None:
                prefix = self._scrub_text(ctx, buf[: unclosed_begin.start()], config)
                ctx.output_guard_hit = True
                ctx.add_tag("output_guard")
                ctx.add_tag("secret_leak_prevented")
                if is_block:
                    ctx.add_tag("output_blocked")
                    ctx.output_guard_buffers.pop(channel, None)
                    ctx.output_guard_buffers.pop(pem_flag_key, None)
                    return str(
                        config.get("block_message")
                        or "【安全合规拦截】模型输出包含敏感凭证或违规内容，已被网关安全护栏拦截。"
                    )
                ctx.output_guard_buffers[pem_flag_key] = "1"
                ctx.output_guard_buffers[channel] = buf[unclosed_begin.end() :][-64:]
                return prefix + "[REDACTED_SECRET]"

        # Hold back any potentially incomplete trailing secret token (e.g. sk-proj-... split mid-token)
        # Only hold back during streaming; non-streaming receives the complete text in one shot.
        held_tail = ""
        work = buf
        if redact_secrets and ctx.stream:
            tm = _TRAILING_SECRET_PREFIX_RE.search(buf)
            if tm is not None and len(buf) - tm.start() <= 256:
                work = buf[: tm.start()]
                held_tail = buf[tm.start() :]

        scrubbed = self._scrub_text(ctx, work, config) if work else ""
        if "output_blocked" in ctx.tags and is_block:
            ctx.output_guard_buffers.pop(channel, None)
            ctx.output_guard_buffers.pop(pem_flag_key, None)
            return scrubbed

        hold = self._hold_len(config)
        if held_tail:
            # B20: Also retain max_word_len suffix of scrubbed when forbidden_words is non-empty
            max_w = max((len(w) for w in words), default=0)
            if max_w > 0 and scrubbed:
                if len(scrubbed) <= max_w:
                    ctx.output_guard_buffers[channel] = scrubbed + held_tail
                    return ""
                ctx.output_guard_buffers[channel] = scrubbed[-max_w:] + held_tail
                return scrubbed[:-max_w]
            ctx.output_guard_buffers[channel] = held_tail
            return scrubbed
        if hold <= 0 or len(scrubbed) <= hold:
            ctx.output_guard_buffers[channel] = scrubbed
            return ""
        emit = scrubbed[:-hold]
        ctx.output_guard_buffers[channel] = scrubbed[-hold:]
        return emit

    def on_stream_chunk(self, ctx: PluginContext, chunk_text: str, config: dict[str, Any]) -> str:
        return self.on_stream_chunk_channel(ctx, chunk_text, config, channel="content")

    def on_stream_flush(self, ctx: PluginContext, config: dict[str, Any], channel: str = "content") -> str:
        pem_flag_key = f"__pem__:{channel}"
        in_pem = ctx.output_guard_buffers.pop(pem_flag_key, None) == "1"
        tail = ctx.output_guard_buffers.pop(channel, "")
        if in_pem:
            return ""
        if not tail or ("output_blocked" in ctx.tags and str(config.get("action") or "redact").strip().lower() == "block"):
            return ""
        return self._scrub_text(ctx, tail, config)

    async def after_response(self, ctx: PluginContext, config: dict[str, Any]) -> str | None:
        # Run fallback scrub only when response was not already scrubbed via on_stream_chunk (e.g. direct plugin invocation)
        if not ctx.stream and not ctx.raw_response_text and ctx.response_text:
            ctx.response_text = self._scrub_text(ctx, ctx.response_text, config)
        if not ctx.stream and not ctx.raw_response_reasoning and ctx.response_reasoning:
            ctx.response_reasoning = self._scrub_text(ctx, ctx.response_reasoning, config)

        if ctx.output_guard_hit:
            if "secret_leak_prevented" in ctx.tags:
                alert_dispatcher.fire_and_forget(
                    event="security_block",
                    dedupe_key=f"output_secret:{ctx.logical_model}",
                    severity="warning",
                    title=f"输出安全护栏拦截密钥泄漏（模型：{ctx.logical_model}）",
                    detail=f"请求 {ctx.request_id} 模型输出包含疑似 API 密钥/私钥凭据，已自动脱敏处理。",
                )
            return "输出安全护栏已拦截并脱敏/阻断敏感内容"
        return None
