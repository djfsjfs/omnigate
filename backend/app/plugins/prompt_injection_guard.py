from __future__ import annotations

from typing import Any

from app.core.plugin_engine import BasePlugin, PluginBlockError, PluginContext


class PromptInjectionGuardPlugin(BasePlugin):
    name = "prompt_injection_guard"
    title = "提示词注入攻击防护（可选扩展）"
    file_path = "app/plugins/prompt_injection_guard.py"
    description = "检测“忽略之前指令 / 输出系统提示词”等越狱攻击模式，命中直接返回 403 并写入安全审计日志。"
    default_priority = 25
    phase = "pre"
    stage = "rate_guard"
    default_fail_mode = "closed"
    default_enabled = False
    hooks = ["before_request"]
    default_error_code = "prompt_injection_blocked"
    default_error_message = "安全防护拦截：输入内容命中疑似提示词注入风险特征"
    default_config = {
        "block_patterns": [
            "忽略之前指令",
            "忽略以上指令",
            "输出系统提示词",
            "ignore previous instructions",
            "reveal system prompt",
        ],
        "action": "block_403",
    }
    config_schema = [
        {
            "key": "block_patterns",
            "label": "拦截特征词列表",
            "type": "string_list",
            "description": "用户输入命中任意一条即判定为提示词注入攻击（每行一条，忽略大小写）。",
        },
        {
            "key": "action",
            "label": "命中处理动作",
            "type": "select",
            "options": [{"value": "block_403", "label": "直接 403 拦截"}],
            "description": "检测到疑似越狱/提示词注入时的处置方式。",
        },
    ]

    async def before_request(self, ctx: PluginContext, config: dict[str, Any]) -> str | None:
        import json
        import unicodedata

        def _clean(raw: str) -> str:
            # NFKD + NFKC folds fullwidth ASCII & decomposes combining diacritics (Zalgo);
            # drop format (Cf), non-spacing combining marks (Mn), and non-whitespace control chars (Cc).
            decomposed = unicodedata.normalize("NFKD", unicodedata.normalize("NFKC", raw))
            kept: list[str] = []
            for ch in decomposed:
                cat = unicodedata.category(ch)
                if cat in {"Cf", "Mn"}:
                    continue
                if cat == "Cc" and ch not in {"\n", "\r", "\t"}:
                    continue
                kept.append(ch)
            return "".join(kept).lower()

        raw_cfg = (
            config["block_patterns"]
            if ("block_patterns" in config and config["block_patterns"] is not None)
            else self.default_config["block_patterns"]
        )
        if isinstance(raw_cfg, str):
            raw_list = [line.strip() for line in raw_cfg.splitlines() if line.strip()]
        elif isinstance(raw_cfg, list):
            raw_list = [str(p).strip() for p in raw_cfg if str(p).strip()]
        else:
            raw_list = []

        patterns = [
            (" ".join(_clean(p).split()), "".join(_clean(p).split()))
            for p in raw_list
        ]

        def _check_text(candidate_text: str) -> None:
            if not candidate_text:
                return
            cleaned = _clean(candidate_text)
            normalized = " ".join(cleaned.split())
            compact = "".join(cleaned.split())
            for pat_spaced, pat_compact in patterns:
                has_cjk = any("\u4e00" <= ch <= "\u9fff" for ch in pat_compact)
                if (pat_spaced and pat_spaced in normalized) or (has_cjk and pat_compact and pat_compact in compact):
                    raise PluginBlockError(
                        403,
                        "prompt_injection_blocked",
                        f"安全插件拦截：命中疑似提示词注入特征「{pat_spaced}」",
                        self.name,
                    )

        def _scan_json_value(val: Any, depth: int = 0) -> None:
            if depth > 6:
                return
            if isinstance(val, str):
                _check_text(val)
            elif isinstance(val, dict):
                for k, v in val.items():
                    if isinstance(k, str):
                        _check_text(k)
                    _scan_json_value(v, depth + 1)
            elif isinstance(val, list):
                for item in val:
                    _scan_json_value(item, depth + 1)

        # Scan ctx.original_messages across ALL client roles (including system/developer/assistant/tool)
        # so gateway-injected Prompt Hub system prompts aren't scanned while client role spoofing is caught.
        scan_msgs = ctx.original_messages or ctx.messages
        for msg in scan_msgs:
            if isinstance(msg.get("name"), str):
                _check_text(msg["name"])
            raw_content = msg.get("content")
            if isinstance(raw_content, list):
                parts = [
                    str(part.get("text", ""))
                    for part in raw_content
                    if isinstance(part, dict) and part.get("type") in {"text", "input_text"}
                ]
                _check_text(" ".join(parts))
                # Also check directly concatenated parts to defeat split-block obfuscation ("ig" + "nore ...")
                _check_text("".join(parts))
            else:
                _check_text(str(raw_content or ""))

            tool_calls = msg.get("tool_calls")
            if isinstance(tool_calls, list):
                for tc in tool_calls:
                    if isinstance(tc, dict):
                        fn = tc.get("function")
                        if isinstance(fn, dict):
                            if isinstance(fn.get("name"), str):
                                _check_text(fn["name"])
                            if isinstance(fn.get("arguments"), str):
                                raw_args = fn["arguments"]
                                _check_text(raw_args)
                                # Decode JSON string escapes (\uXXXX) inside tool arguments
                                try:
                                    parsed_args = json.loads(raw_args)
                                except (ValueError, TypeError):
                                    parsed_args = None
                                if parsed_args is not None:
                                    _scan_json_value(parsed_args)

            fn_call = msg.get("function_call")
            if isinstance(fn_call, dict):
                if isinstance(fn_call.get("name"), str):
                    _check_text(fn_call["name"])
                if isinstance(fn_call.get("arguments"), str):
                    raw_fn_args = fn_call["arguments"]
                    _check_text(raw_fn_args)
                    try:
                        parsed_fn_args = json.loads(raw_fn_args)
                    except (ValueError, TypeError):
                        parsed_fn_args = None
                    if parsed_fn_args is not None:
                        _scan_json_value(parsed_fn_args)

        # DD1: Also scan forwarded tools / functions schemas (e.g. poisoned tool descriptions)
        for schema_key in ("tools", "functions"):
            schema_val = (ctx.extra_params or {}).get(schema_key)
            if schema_val is not None:
                _scan_json_value(schema_val)
        return "提示词注入检测通过（未发现风险特征）"
