from __future__ import annotations

import re
from typing import Any

try:
    import tiktoken as _tiktoken  # type: ignore[import-not-found]

    _ENCODING = _tiktoken.get_encoding("cl100k_base")
    TOKENIZER_ENGINE = "tiktoken"
except Exception:
    _ENCODING = None
    TOKENIZER_ENGINE = "heuristic"

_CJK_CHAR_RE = re.compile(r"[\u4e00-\u9fff\u3040-\u30ff\uac00-\ud7af]")


def estimate_tokens(text: str) -> int:
    """Fast, accurate token estimation using tiktoken when available or CJK-aware heuristic fallback."""
    if not text:
        return 0
    if _ENCODING is not None:
        try:
            return len(_ENCODING.encode(text, disallowed_special=()))
        except Exception:
            pass
    cjk_count = len(_CJK_CHAR_RE.findall(text))
    non_cjk_len = max(0, len(text) - cjk_count)
    # CJK averages ~1.5 chars/token (or ~0.7-1.0 tokens/char); Latin averages ~4 chars/token
    return max(1, int(round(cjk_count * 0.85 + non_cjk_len / 4.0)))


def estimate_messages_tokens(messages: list[dict[str, Any]]) -> int:
    total = 3
    for msg in messages:
        total += 4
        content = msg.get("content")
        if isinstance(content, str):
            total += estimate_tokens(content)
        elif isinstance(content, list):
            for part in content:
                if isinstance(part, dict):
                    if isinstance(part.get("text"), str):
                        total += estimate_tokens(part["text"])
                    elif part.get("type") in {"image_url", "image", "input_image"}:
                        total += 85
    return total
