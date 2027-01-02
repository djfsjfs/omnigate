from __future__ import annotations

import json
from typing import Any

try:
    import orjson as _orjson  # type: ignore[import-not-found]

    JSON_ENGINE = "orjson"
except ImportError:
    _orjson = None
    JSON_ENGINE = "stdlib"


def fast_dumps(obj: Any) -> str:
    """Fast compact JSON serialization (uses orjson when installed, stdlib json fallback)."""
    if _orjson is not None:
        return _orjson.dumps(obj, option=_orjson.OPT_NON_STR_KEYS).decode("utf-8")
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))


def fast_dumps_bytes(obj: Any) -> bytes:
    if _orjson is not None:
        return _orjson.dumps(obj, option=_orjson.OPT_NON_STR_KEYS)
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def fast_loads(raw: str | bytes | bytearray) -> Any:
    if _orjson is not None:
        return _orjson.loads(raw)
    return json.loads(raw)
