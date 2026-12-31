from __future__ import annotations

import json
import re
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import SystemSetting

REPLAY_SETTING_KEY = "replay_capture_config"

# Ordered from most specific (multi-line keys & tokens) to generic numeric patterns so
# API keys containing 11-digit substrings are never partially corrupted into [PHONE].
_PII_REDACT_PATTERNS = [
    (re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH |DSA )?PRIVATE KEY-----[\s\S]*?(?:-----END [A-Z ]+PRIVATE KEY-----|$)"), "[PRIVATE_KEY]"),
    (
        re.compile(
            r"(?<![A-Za-z0-9_\-])(?:sk-(?:proj-|ant-|omni-)?[A-Za-z0-9_\-]{12,}|AKIA[0-9A-Z]{16}|LTAI[0-9A-Za-z]{16,24}|AKID[0-9A-Za-z]{20,36}|ghp_[A-Za-z0-9]{20,}|glpat-[A-Za-z0-9_\-]{18,})(?![A-Za-z0-9_\-])"
        ),
        "[SECRET]",
    ),
    (re.compile(r"(?<![A-Za-z0-9._%+\-])[A-Za-z0-9._%+\-]+@[A-Za-z0-9\-]+(?:\.[A-Za-z0-9\-]+)+(?![A-Za-z0-9])"), "[EMAIL]"),
    (re.compile(r"(?<!\d)\d{17}[\dXx](?!\d)"), "[IDCARD]"),
    (re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)"), "[PHONE]"),
]


class ReplayCaptureManager:
    """Controls safe full-request snapshot capture for Audit Log One-Click Replay (#8)."""

    def __init__(self) -> None:
        self._enabled: bool = True
        self._max_bytes: int = 16384
        self._mask_pii: bool = True

    def get_config(self) -> dict[str, Any]:
        return {
            "enabled": self._enabled,
            "max_bytes": self._max_bytes,
            "mask_pii": self._mask_pii,
        }

    async def sync_from_db(self, db: AsyncSession) -> dict[str, Any]:
        row = await db.get(SystemSetting, REPLAY_SETTING_KEY)
        if row and row.value_json:
            try:
                data = json.loads(row.value_json)
                if isinstance(data, dict):
                    self._enabled = bool(data.get("enabled", self._enabled))
                    self._max_bytes = max(1024, min(65536, int(data.get("max_bytes", self._max_bytes))))
                    self._mask_pii = bool(data.get("mask_pii", self._mask_pii))
            except (json.JSONDecodeError, ValueError):
                pass
        return self.get_config()

    async def save_config(self, db: AsyncSession, payload: dict[str, Any]) -> dict[str, Any]:
        self._enabled = bool(payload.get("enabled", True))
        self._max_bytes = max(1024, min(65536, int(payload.get("max_bytes", 16384))))
        self._mask_pii = bool(payload.get("mask_pii", True))
        stored = self.get_config()
        row = await db.get(SystemSetting, REPLAY_SETTING_KEY)
        if row is None:
            db.add(SystemSetting(key=REPLAY_SETTING_KEY, value_json=json.dumps(stored, ensure_ascii=False)))
        else:
            row.value_json = json.dumps(stored, ensure_ascii=False)
        await db.commit()
        return stored

    def _sanitize_text(self, s: str) -> str:
        if not self._mask_pii or not s:
            return s
        out = s
        for pat, rep in _PII_REDACT_PATTERNS:
            out = pat.sub(rep, out)
        return out

    def sanitize_text(self, s: str) -> str:
        """Public helper to redact PII/secrets in audit previews and eval records."""
        return self._sanitize_text(s)

    def build_snapshot_json(self, ctx: Any) -> str:
        if not self._enabled:
            return ""
        msgs: list[dict[str, Any]] = []
        for m in getattr(ctx, "original_messages", []) or []:
            role = str(m.get("role") or "user")
            content = m.get("content")
            out_m: dict[str, Any] = {"role": role}
            if isinstance(content, str):
                out_m["content"] = self._sanitize_text(content)
            elif isinstance(content, list):
                sanitized_parts = []
                for p in content:
                    if isinstance(p, dict) and p.get("type") in {"text", "input_text"}:
                        sanitized_parts.append({"type": p.get("type"), "text": self._sanitize_text(str(p.get("text") or ""))})
                    elif isinstance(p, dict):
                        sanitized_parts.append({"type": p.get("type", "media")})
                out_m["content"] = sanitized_parts
            elif content is None and m.get("tool_calls"):
                out_m["content"] = None
            else:
                continue

            if role == "assistant" and isinstance(m.get("tool_calls"), list) and m["tool_calls"]:
                sanitized_tcs = []
                for tc in m["tool_calls"]:
                    if not isinstance(tc, dict):
                        continue
                    tc_copy = dict(tc)
                    fn = tc.get("function")
                    if isinstance(fn, dict):
                        fn_copy = dict(fn)
                        if isinstance(fn_copy.get("arguments"), str):
                            fn_copy["arguments"] = self._sanitize_text(fn_copy["arguments"])
                        tc_copy["function"] = fn_copy
                    sanitized_tcs.append(tc_copy)
                if sanitized_tcs:
                    out_m["tool_calls"] = sanitized_tcs
            if role == "tool" and m.get("tool_call_id"):
                out_m["tool_call_id"] = str(m["tool_call_id"])
            if m.get("name"):
                out_m["name"] = str(m["name"])
            msgs.append(out_m)
        payload: dict[str, Any] = {
            "model": getattr(ctx, "logical_model", ""),
            "messages": msgs,
            "temperature": getattr(ctx, "temperature", None),
            "max_tokens": getattr(ctx, "max_tokens", None),
        }
        extra = getattr(ctx, "extra_params", None) or {}
        for extra_k in ("tools", "tool_choice", "response_format"):
            if extra.get(extra_k) is not None:
                payload[extra_k] = extra[extra_k]
        raw = json.dumps(payload, ensure_ascii=False)
        if len(raw.encode("utf-8")) > self._max_bytes:
            # Trim long message contents safely (both str and list text blocks) so valid JSON is preserved
            for m in payload["messages"]:
                if isinstance(m.get("content"), str) and len(m["content"]) > 600:
                    m["content"] = m["content"][:600] + "...[truncated]"
                elif isinstance(m.get("content"), list):
                    for part in m["content"]:
                        if (
                            isinstance(part, dict)
                            and part.get("type") in {"text", "input_text"}
                            and isinstance(part.get("text"), str)
                            and len(part["text"]) > 600
                        ):
                            part["text"] = part["text"][:600] + "...[truncated]"
            raw = json.dumps(payload, ensure_ascii=False)
            if len(raw.encode("utf-8")) > self._max_bytes:
                return ""
        return raw


replay_capture = ReplayCaptureManager()
