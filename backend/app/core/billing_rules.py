from __future__ import annotations

import ast
import copy
import json
import math
import struct
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any

# Supported model billing modes stored in ProviderModel.billing_mode
VALID_BILLING_MODES = frozenset(
    {
        "token",
        "per_image",
        "per_10k_chars",
        "per_minute",
        "per_request",
        "tiered_matrix",
        "custom_formula",
        "realtime_ws",
        "plugin",
    }
)

_MAX_FORMULA_LEN = 512
_MAX_AST_NODES = 128
_MAX_EXPONENT = 10.0

_SAFE_FORMULA_FUNCS: dict[str, Any] = {
    "min": min,
    "max": max,
    "round": round,
    "abs": abs,
    "ceil": lambda x: float(math.ceil(float(x))),
    "floor": lambda x: float(math.floor(float(x))),
}

_SAFE_PIPES = frozenset({"len", "int", "float", "str", "lower", "upper", "ceil", "floor", "nonneg"})


def parse_wav_duration_sec(data: bytes) -> float | None:
    """Parse exact duration in seconds from a RIFF/WAVE binary header (stdlib only, no external deps)."""
    if not data or len(data) < 44:
        return None
    if data[:4] != b"RIFF" or data[8:12] != b"WAVE":
        return None
    pos = 12
    byte_rate = 0
    data_size = 0
    total_len = len(data)
    while pos + 8 <= total_len:
        chunk_id = data[pos : pos + 4]
        chunk_size = struct.unpack_from("<I", data, pos + 4)[0]
        chunk_start = pos + 8
        if chunk_id == b"fmt " and chunk_start + 16 <= total_len:
            _audio_fmt, _channels, _sample_rate, byte_rate = struct.unpack_from("<HHII", data, chunk_start)
        elif chunk_id == b"data":
            data_size = min(chunk_size, max(0, total_len - chunk_start))
            break
        # RIFF chunks are word-aligned (2-byte boundary)
        pos = chunk_start + chunk_size + (chunk_size % 2)
    if byte_rate > 0 and data_size > 0:
        return round(data_size / float(byte_rate), 4)
    return None


def estimate_audio_duration_sec(data: bytes, mime_type: str = "", filename: str = "") -> float:
    """Best-effort audio duration in seconds: exact WAV header first, else conservative bitrate estimate."""
    wav_dur = parse_wav_duration_sec(data)
    if wav_dur is not None and wav_dur > 0:
        return wav_dur
    if not data:
        return 0.0
    lower_hint = f"{mime_type} {filename}".lower()
    if "pcm" in lower_hint:
        # 24kHz 16-bit mono PCM = 48,000 bytes/sec
        return round(len(data) / 48000.0, 4)
    # MP3/OGG/M4A typical speech bitrate ~16 KB/s (128 kbps)
    return round(max(0.1, len(data) / 16000.0), 4)


def _apply_pipe(value: Any, pipe_name: str) -> Any:
    if value is None:
        return None
    p = pipe_name.strip().lower()
    if p == "len":
        if isinstance(value, (str, bytes, bytearray, list, tuple, dict)):
            return len(value)
        return len(str(value))
    if p == "int":
        try:
            return int(float(value))
        except (TypeError, ValueError):
            return 0
    if p == "float":
        try:
            val = float(value)
            return val if math.isfinite(val) else 0.0
        except (TypeError, ValueError):
            return 0.0
    if p == "str":
        return str(value)
    if p == "lower":
        return str(value).strip().lower()
    if p == "upper":
        return str(value).strip().upper()
    if p == "ceil":
        try:
            return float(math.ceil(float(value)))
        except (TypeError, ValueError):
            return 0.0
    if p == "floor":
        try:
            return float(math.floor(float(value)))
        except (TypeError, ValueError):
            return 0.0
    if p == "nonneg":
        try:
            v = float(value)
            return max(0.0, v) if math.isfinite(v) else 0.0
        except (TypeError, ValueError):
            return 0.0
    return value


def resolve_dotted_path(sources: dict[str, Any], expr: str) -> Any:
    """
    Resolve a declarative path expression against `sources` (`request`, `response`, `ws`, `ctx`).

    Examples:
      - "response.data|len"
      - "request.input|len"
      - "response.usage.video_tokens|int"
      - "request.resolution|lower"
      - "ws.audio_in_sec|float"
    """
    raw = str(expr or "").strip()
    if not raw:
        return None
    parts = [p.strip() for p in raw.split("|")]
    path_str = parts[0]
    pipes = parts[1:]

    segments = [seg.strip() for seg in path_str.split(".") if seg.strip()]
    if not segments:
        return None

    cur: Any = sources
    for seg in segments:
        if isinstance(cur, dict):
            if seg in cur:
                cur = cur[seg]
            else:
                return None
        elif isinstance(cur, (list, tuple)):
            try:
                idx = int(seg)
                cur = cur[idx]
            except (ValueError, IndexError):
                return None
        else:
            return None
        if cur is None:
            return None

    for pipe_name in pipes:
        cur = _apply_pipe(cur, pipe_name)
    return cur


def extract_billing_metrics_with_sources(
    extractors: dict[str, Any] | None,
    sources: dict[str, Any],
    base_metrics: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], dict[str, str]]:
    """
    Evaluate declarative extractor rules against request/response/ws/ctx payloads,
    returning `(metrics, matched_sources)` where `matched_sources[field]` records
    either the matched path expression (e.g. `"response.duration|float"`), `"default"`,
    or `"base_metrics"`.
    """
    result: dict[str, Any] = dict(base_metrics or {})
    matched_sources: dict[str, str] = {k: "base_metrics" for k in result}
    if not isinstance(extractors, dict):
        return result, matched_sources

    _SOURCE_PREFIXES = ("request.", "response.", "ws.", "ctx.")
    for field_name, spec in extractors.items():
        key = str(field_name or "").strip()
        if not key:
            continue
        candidates = spec if isinstance(spec, list) else [spec]
        resolved: Any = None
        source_label = ""
        for item in candidates:
            if isinstance(item, str):
                stripped = item.strip()
                if stripped.startswith(_SOURCE_PREFIXES):
                    val = resolve_dotted_path(sources, stripped)
                    if val is not None and val != "":
                        resolved = val
                        source_label = stripped
                        break
                else:
                    # Literal string default fallback
                    resolved = stripped
                    source_label = "default"
                    break
            elif item is not None:
                resolved = item
                source_label = "default"
                break
        if resolved is not None:
            result[key] = resolved
            matched_sources[key] = source_label
    return result, matched_sources


def extract_billing_metrics(
    extractors: dict[str, Any] | None,
    sources: dict[str, Any],
    base_metrics: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """
    Evaluate declarative extractor rules against request/response/ws/ctx payloads.

    Each entry in `extractors` maps `field_name` to:
      - A single path string (e.g. `"response.duration|float"`), OR
      - A fallback chain list (e.g. `["response.resolution|lower", "request.resolution|lower", "720p"]`),
        where strings starting with `request.`, `response.`, `ws.`, `ctx.` are evaluated as paths,
        and any non-path value (int/float/bool/literal string) acts as the fallback default!
    """
    metrics, _ = extract_billing_metrics_with_sources(extractors, sources, base_metrics=base_metrics)
    return metrics


# ==================== SAFE AST FORMULA ENGINE ====================


def _validate_ast_node(node: ast.AST, counter: list[int]) -> None:
    counter[0] += 1
    if counter[0] > _MAX_AST_NODES:
        raise ValueError(f"计费公式过于复杂（AST 节点数超过上限 {_MAX_AST_NODES}）")

    if isinstance(node, ast.Expression):
        _validate_ast_node(node.body, counter)
    elif isinstance(node, ast.Constant):
        if not isinstance(node.value, (int, float, str, bool)):
            raise ValueError(f"计费公式包含不支持的常量类型：{type(node.value).__name__}")
        if isinstance(node.value, float) and not math.isfinite(node.value):
            raise ValueError("计费公式不允许 NaN 或 Infinity")
    elif isinstance(node, ast.Name):
        if node.id.startswith("_"):
            raise ValueError(f"计费公式禁止访问私有标识符：{node.id}")
    elif isinstance(node, ast.BinOp):
        if not isinstance(node.op, (ast.Add, ast.Sub, ast.Mult, ast.Div, ast.FloorDiv, ast.Mod, ast.Pow)):
            raise ValueError(f"计费公式不支持运算符：{type(node.op).__name__}")
        _validate_ast_node(node.left, counter)
        _validate_ast_node(node.right, counter)
    elif isinstance(node, ast.UnaryOp):
        if not isinstance(node.op, (ast.UAdd, ast.USub, ast.Not)):
            raise ValueError(f"计费公式不支持一元运算符：{type(node.op).__name__}")
        _validate_ast_node(node.operand, counter)
    elif isinstance(node, ast.BoolOp):
        if not isinstance(node.op, (ast.And, ast.Or)):
            raise ValueError("计费公式仅支持 and/or 布尔运算")
        for v in node.values:
            _validate_ast_node(v, counter)
    elif isinstance(node, ast.Compare):
        _validate_ast_node(node.left, counter)
        for op in node.ops:
            if not isinstance(
                op, (ast.Eq, ast.NotEq, ast.Lt, ast.LtE, ast.Gt, ast.GtE, ast.In, ast.NotIn)
            ):
                raise ValueError(f"计费公式不支持比较运算符：{type(op).__name__}")
        for comp in node.comparators:
            _validate_ast_node(comp, counter)
    elif isinstance(node, ast.IfExp):
        _validate_ast_node(node.test, counter)
        _validate_ast_node(node.body, counter)
        _validate_ast_node(node.orelse, counter)
    elif isinstance(node, (ast.Tuple, ast.List)):
        for elt in node.elts:
            _validate_ast_node(elt, counter)
    elif isinstance(node, ast.Call):
        if not isinstance(node.func, ast.Name) or node.func.id not in _SAFE_FORMULA_FUNCS:
            fn_name = node.func.id if isinstance(node.func, ast.Name) else type(node.func).__name__
            raise ValueError(
                f"计费公式仅允许调用安全数学函数 {sorted(_SAFE_FORMULA_FUNCS.keys())}，禁止调用：{fn_name}"
            )
        if node.keywords:
            raise ValueError("计费公式函数调用不支持关键字参数")
        for arg in node.args:
            _validate_ast_node(arg, counter)
    else:
        raise ValueError(f"计费公式包含禁止的语法节点：{type(node).__name__}")


def validate_billing_formula(expr: str) -> ast.Expression:
    """Parse and strictly validate a billing formula AST before saving or executing."""
    cleaned = str(expr or "").strip()
    if not cleaned:
        raise ValueError("计费公式不能为空")
    if len(cleaned) > _MAX_FORMULA_LEN:
        raise ValueError(f"计费公式长度不能超过 {_MAX_FORMULA_LEN} 个字符")
    try:
        tree = ast.parse(cleaned, mode="eval")
    except SyntaxError as exc:
        raise ValueError(f"计费公式语法错误：{exc.msg}") from exc
    _validate_ast_node(tree, [0])
    return tree


def _eval_ast_node(node: ast.AST, env: dict[str, Any]) -> Any:
    if isinstance(node, ast.Expression):
        return _eval_ast_node(node.body, env)
    if isinstance(node, ast.Constant):
        return node.value
    if isinstance(node, ast.Name):
        if node.id in env:
            return env[node.id]
        # Missing numeric variable defaults to 0.0 so optional metrics don't crash formulas
        return 0.0
    if isinstance(node, ast.UnaryOp):
        val = _eval_ast_node(node.operand, env)
        if isinstance(node.op, ast.UAdd):
            return +float(val)
        if isinstance(node.op, ast.USub):
            return -float(val)
        if isinstance(node.op, ast.Not):
            return not bool(val)
    if isinstance(node, ast.BinOp):
        left = float(_eval_ast_node(node.left, env))
        right = float(_eval_ast_node(node.right, env))
        if isinstance(node.op, ast.Add):
            return left + right
        if isinstance(node.op, ast.Sub):
            return left - right
        if isinstance(node.op, ast.Mult):
            return left * right
        if isinstance(node.op, ast.Div):
            return 0.0 if right == 0 else left / right
        if isinstance(node.op, ast.FloorDiv):
            return 0.0 if right == 0 else left // right
        if isinstance(node.op, ast.Mod):
            return 0.0 if right == 0 else left % right
        if isinstance(node.op, ast.Pow):
            if abs(right) > _MAX_EXPONENT:
                raise ValueError(f"计费公式指数不能超过 {_MAX_EXPONENT}")
            try:
                res = left ** right
            except (OverflowError, ZeroDivisionError) as exc:
                raise ValueError(f"计费公式幂运算溢出或非法：{exc}") from exc
            if isinstance(res, complex) or not math.isfinite(float(res)):
                raise ValueError("计费公式幂运算产生无效数值或复数")
            return float(res)
    if isinstance(node, ast.BoolOp):
        if isinstance(node.op, ast.And):
            res: Any = True
            for v in node.values:
                res = _eval_ast_node(v, env)
                if not res:
                    return res
            return res
        res = False
        for v in node.values:
            res = _eval_ast_node(v, env)
            if res:
                return res
        return res
    if isinstance(node, ast.Compare):
        left_val = _eval_ast_node(node.left, env)
        for op, comp in zip(node.ops, node.comparators):
            right_val = _eval_ast_node(comp, env)
            if isinstance(op, ast.Eq):
                ok = left_val == right_val
            elif isinstance(op, ast.NotEq):
                ok = left_val != right_val
            elif isinstance(op, ast.Lt):
                ok = left_val < right_val
            elif isinstance(op, ast.LtE):
                ok = left_val <= right_val
            elif isinstance(op, ast.Gt):
                ok = left_val > right_val
            elif isinstance(op, ast.GtE):
                ok = left_val >= right_val
            elif isinstance(op, ast.In):
                ok = left_val in right_val
            elif isinstance(op, ast.NotIn):
                ok = left_val not in right_val
            else:
                ok = False
            if not ok:
                return False
            left_val = right_val
        return True
    if isinstance(node, ast.IfExp):
        return _eval_ast_node(node.body, env) if _eval_ast_node(node.test, env) else _eval_ast_node(node.orelse, env)
    if isinstance(node, (ast.Tuple, ast.List)):
        return [_eval_ast_node(e, env) for e in node.elts]
    if isinstance(node, ast.Call):
        fn = _SAFE_FORMULA_FUNCS[node.func.id]  # validated
        args = [_eval_ast_node(a, env) for a in node.args]
        return fn(*args)
    raise ValueError(f"不支持的公式节点：{type(node).__name__}")


def eval_billing_formula(expr: str, variables: dict[str, Any]) -> float:
    """Safely evaluate a validated billing formula and return a non-negative finite CNY amount."""
    tree = validate_billing_formula(expr)
    raw_val = _eval_ast_node(tree, variables)
    val = float(raw_val)
    if not math.isfinite(val):
        raise ValueError("计费公式计算结果不是有效数值")
    return max(0.0, val)


# ==================== PLUGGABLE BILLING RULE ARCHITECTURE ====================


@dataclass
class BillingRuleResult:
    base_cost_cny: float
    plugin_name: str
    billing_mode: str
    extracted_metrics: dict[str, Any] = field(default_factory=dict)
    matched_tier: str = ""
    formula_used: str = ""
    detail: str = ""
    extracted_sources: dict[str, str] = field(default_factory=dict)


class BaseBillingRulePlugin(ABC):
    """
    Base class for pluggable multimodal / custom billing rules.

    Built-in plugins and external hot-reloaded Python plugins under `plugins_ext/*.py`
    both subclass `BaseBillingRulePlugin` and register into `billing_rule_registry`.
    """

    name: str = ""
    title: str = ""
    description: str = ""
    supported_modes: list[str] = []
    default_config: dict[str, Any] = {}
    config_schema: list[dict[str, Any]] = []

    def validate_config(self, config: dict[str, Any], billing_mode: str) -> dict[str, Any]:
        """Validate and normalize model billing_config before saving to DB."""
        if not isinstance(config, dict):
            raise ValueError("billing_config 必须为 JSON 对象")
        formula = str(config.get("formula") or "").strip()
        if formula:
            validate_billing_formula(formula)
        extractors = config.get("extractors")
        if extractors is not None and not isinstance(extractors, dict):
            raise ValueError("billing_config.extractors 必须为字典对象")
        return config

    @abstractmethod
    def calculate(
        self,
        *,
        billing_mode: str,
        config: dict[str, Any],
        sources: dict[str, Any],
        model_prices: dict[str, float],
    ) -> BillingRuleResult:
        """Compute base CNY cost BEFORE model-level discount_rate & off-peak multiplier."""


def _num(val: Any, default: float = 0.0) -> float:
    try:
        v = float(val)
        return v if math.isfinite(v) else default
    except (TypeError, ValueError):
        return default


def _default_extractors_for_mode(billing_mode: str) -> dict[str, list[Any]]:
    if billing_mode == "per_image":
        return {
            "image_count": ["response.data|len", "ctx.image_count|int", "request.n|int", 1],
            "resolution": ["response.resolution|lower", "request.size|lower", "request.resolution|lower", "ctx.resolution|lower", "1024x1024"],
            "quality": ["request.quality|lower", "ctx.quality|lower", "standard"],
        }
    if billing_mode == "per_10k_chars":
        return {
            "char_count": ["ctx.char_count|int", "request.input|len", "response.text|len", 0],
        }
    if billing_mode == "per_minute":
        return {
            "duration_sec": ["response.duration|float", "ctx.duration_sec|float", "ws.duration_sec|float", "request.duration|float", 0.0],
        }
    if billing_mode == "per_request":
        return {
            "request_count": ["ctx.request_count|int", 1],
        }
    if billing_mode == "realtime_ws":
        return {
            "input_text_tokens": ["ws.input_text_tokens|int", "ctx.prompt_tokens|int", 0],
            "output_text_tokens": ["ws.output_text_tokens|int", "ctx.completion_tokens|int", 0],
            "input_audio_tokens": ["ws.input_audio_tokens|int", 0],
            "output_audio_tokens": ["ws.output_audio_tokens|int", 0],
            "cached_tokens": ["ws.cached_tokens|int", "ctx.cached_tokens|int", 0],
            "cached_text_tokens": ["ws.cached_text_tokens|int", 0],
            "cached_audio_tokens": ["ws.cached_audio_tokens|int", 0],
            "duration_sec": ["ws.duration_sec|float", "ctx.duration_sec|float", 0.0],
            "audio_in_sec": ["ws.audio_in_sec|float", 0.0],
            "audio_out_sec": ["ws.audio_out_sec|float", 0.0],
        }
    return {
        "prompt_tokens": ["response.usage.prompt_tokens|int", "response.usage.input_tokens|int", "ctx.prompt_tokens|int", 0],
        "completion_tokens": ["response.usage.completion_tokens|int", "response.usage.output_tokens|int", "ctx.completion_tokens|int", 0],
        "cached_tokens": ["ctx.cached_tokens|int", 0],
        "total_tokens": ["response.usage.total_tokens|int", "ctx.total_tokens|int", 0],
        "resolution": ["response.resolution|lower", "request.resolution|lower", "request.size|lower", "ctx.resolution|lower", "default"],
        "quality": ["response.quality|lower", "request.quality|lower", "ctx.quality|lower", "standard"],
        "duration_sec": ["response.duration|float", "request.duration|float", "ctx.duration_sec|float", 0.0],
        "image_count": ["response.data|len", "request.n|int", "ctx.image_count|int", 0],
        "char_count": ["ctx.char_count|int", "request.input|len", 0],
        "fps": ["response.fps|int", "request.fps|int", "ctx.fps|int", 0],
    }


def _merge_extractors(billing_mode: str, custom_extractors: dict[str, Any] | None) -> dict[str, Any]:
    merged = copy.deepcopy(_default_extractors_for_mode(billing_mode))
    if isinstance(custom_extractors, dict):
        merged.update(custom_extractors)
    return merged


class StandardMultimodalBillingPlugin(BaseBillingRulePlugin):
    """内置标准多模态计费插件：按张 (per_image) / 按万字 (per_10k_chars) / 按分钟 (per_minute) / 按次 (per_request)。"""

    name = "standard_multimodal"
    title = "标准多模态计费（按张 / 按万字 / 按分钟 / 按次）"
    description = "面向文生图、TTS 语音合成、Whisper/ASR 语音转写及按次调用模型的开箱即用精准计费引擎。"
    supported_modes = ["per_image", "per_10k_chars", "per_minute", "per_request"]
    default_config = {
        "unit_price": 0.08,
        "min_charge_cny": 0.0,
        "round_up_seconds": 0,
    }
    config_schema = [
        {"key": "unit_price", "label": "单位单价 (CNY)", "type": "number", "description": "每张 / 每万字符 / 每分钟 / 每次人民币单价"},
        {"key": "min_charge_cny", "label": "最低消费 (CNY)", "type": "number", "description": "单次请求最低计费金额（可选，默认 0）"},
        {"key": "round_up_seconds", "label": "按分钟最小计费步长(秒)", "type": "number", "description": "仅 per_minute 生效，如 1 表示不足 1 秒按 1 秒计，0 表示精确按秒折算"},
    ]

    def validate_config(self, config: dict[str, Any], billing_mode: str) -> dict[str, Any]:
        super().validate_config(config, billing_mode)
        price = _num(
            config.get("unit_price", config.get("price_per_unit", config.get("price_per_image", config.get("price_per_10k_chars", config.get("price_per_minute", config.get("price_per_request", 0.0)))))),
            -1.0,
        )
        if price < 0:
            raise ValueError("单价 unit_price 不能为负数")
        if _num(config.get("min_charge_cny", 0.0), 0.0) < 0:
            raise ValueError("最低消费 min_charge_cny 不能为负数")
        return config

    def calculate(
        self,
        *,
        billing_mode: str,
        config: dict[str, Any],
        sources: dict[str, Any],
        model_prices: dict[str, float],
    ) -> BillingRuleResult:
        metrics, extracted_sources = extract_billing_metrics_with_sources(
            _merge_extractors(billing_mode, config.get("extractors")), sources
        )
        min_charge = max(0.0, _num(config.get("min_charge_cny", 0.0)))

        if billing_mode == "per_image":
            unit_price = max(0.0, _num(config.get("unit_price", config.get("price_per_image", 0.0))))
            count = max(0.0, _num(metrics.get("image_count", 1)))
            base = count * unit_price
            detail = f"按张计费：{int(count)} 张 × ¥{unit_price}/张"
        elif billing_mode == "per_10k_chars":
            unit_price = max(0.0, _num(config.get("unit_price", config.get("price_per_10k_chars", 0.0))))
            chars = max(0.0, _num(metrics.get("char_count", 0)))
            base = (chars / 10_000.0) * unit_price
            detail = f"按万字计费：{int(chars)} 字符 × ¥{unit_price}/万字"
        elif billing_mode == "per_minute":
            unit_price = max(0.0, _num(config.get("unit_price", config.get("price_per_minute", 0.0))))
            sec = max(0.0, _num(metrics.get("duration_sec", 0.0)))
            step = max(0, int(_num(config.get("round_up_seconds", 0))))
            billed_sec = math.ceil(sec / step) * step if (step > 0 and sec > 0) else sec
            base = (billed_sec / 60.0) * unit_price
            metrics["billed_duration_sec"] = round(billed_sec, 4)
            extracted_sources["billed_duration_sec"] = "derived:round_up_seconds"
            detail = f"按分钟计费：{billed_sec:.2f} 秒 × ¥{unit_price}/分钟"
        else:  # per_request
            unit_price = max(0.0, _num(config.get("unit_price", config.get("price_per_request", 0.0))))
            req_cnt = max(0.0, _num(metrics.get("request_count", 1)))
            base = req_cnt * unit_price
            detail = f"按次计费：{int(req_cnt)} 次 × ¥{unit_price}/次"

        if base > 0 and min_charge > 0:
            base = max(base, min_charge)
        elif base == 0 and billing_mode == "per_request" and min_charge > 0:
            base = min_charge

        return BillingRuleResult(
            base_cost_cny=round(base, 6),
            plugin_name=self.name,
            billing_mode=billing_mode,
            extracted_metrics=metrics,
            detail=detail,
            extracted_sources=extracted_sources,
        )


class TieredMatrixBillingPlugin(BaseBillingRulePlugin):
    """
    多维阶梯/矩阵单价 + 可选公式插件。
    典型场景：
      - 腾讯视频大模型：按分辨率 (720p / 1080p) 区分每秒单价 + Token 复合单价
      - 文生图高清矩阵：按 resolution+quality (1024x1024:standard / 1024x1024:hd / 1792x1024:hd) 查单价表
    """

    name = "tiered_matrix"
    title = "多维单价矩阵 + 公式计费（视频分辨率+Token / 图像尺寸质量）"
    description = "按提取的维度字段（如 resolution、resolution+quality）匹配档位单价字典，支持内置复合结算或自定义安全公式。"
    supported_modes = ["tiered_matrix", "plugin"]
    default_config = {
        "tier_fields": ["resolution"],
        "tier_separator": ":",
        "default_tier": "default",
        "tiers": {
            "720p": {"price_per_sec": 0.10, "price_per_1m_tokens": 12.0, "base_fee": 0.0},
            "1080p": {"price_per_sec": 0.20, "price_per_1m_tokens": 24.0, "base_fee": 0.0},
            "default": {"price_per_sec": 0.10, "price_per_1m_tokens": 12.0, "base_fee": 0.0},
        },
        "formula": "base_fee + duration_sec * price_per_sec + (total_tokens / 1000000) * price_per_1m_tokens",
    }
    config_schema = [
        {"key": "tier_fields", "label": "分档维度字段列表", "type": "json", "description": "如 [\"resolution\"] 或 [\"resolution\", \"quality\"]"},
        {"key": "tiers", "label": "各档位单价映射表", "type": "json", "description": "每个档位对应一组变量（如 price_per_sec、price_per_1m_tokens、unit_price 等），自动注入公式变量"},
        {"key": "extractors", "label": "字段提取规则 (JSON)", "type": "json", "description": "声明从 request.* / response.* / ws.* / ctx.* 提取业务字段"},
        {"key": "formula", "label": "自定义计费公式", "type": "string", "description": "留空则按常见字段自动求和；填写则使用安全 AST 公式引擎执行"},
    ]

    def validate_config(self, config: dict[str, Any], billing_mode: str) -> dict[str, Any]:
        super().validate_config(config, billing_mode)
        tiers = config.get("tiers")
        if not isinstance(tiers, dict) or not tiers:
            raise ValueError("tiered_matrix 必须配置非空的 tiers 档位单价表")
        for tier_key, tier_rates in tiers.items():
            if not isinstance(tier_rates, dict):
                raise ValueError(f"档位 '{tier_key}' 的单价配置必须为字典对象")
            for rk, rv in tier_rates.items():
                if isinstance(rv, (int, float)) and (not math.isfinite(float(rv)) or float(rv) < 0):
                    raise ValueError(f"档位 '{tier_key}' 中的单价字段 '{rk}' 必须为非负有限数值")
        return config

    def calculate(
        self,
        *,
        billing_mode: str,
        config: dict[str, Any],
        sources: dict[str, Any],
        model_prices: dict[str, float],
    ) -> BillingRuleResult:
        metrics, extracted_sources = extract_billing_metrics_with_sources(
            _merge_extractors(billing_mode, config.get("extractors")), sources
        )
        # Ensure total_tokens is always populated even if upstream only gave prompt + completion
        prompt_t = _num(metrics.get("prompt_tokens", 0))
        comp_t = _num(metrics.get("completion_tokens", 0))
        if _num(metrics.get("total_tokens", 0)) <= 0 and (prompt_t + comp_t) > 0:
            metrics["total_tokens"] = int(prompt_t + comp_t)
            extracted_sources["total_tokens"] = "derived:prompt_tokens+completion_tokens"

        tier_fields = config.get("tier_fields") or ([config["tier_field"]] if config.get("tier_field") else ["resolution"])
        if isinstance(tier_fields, str):
            tier_fields = [tier_fields]
        sep = str(config.get("tier_separator") or ":")
        key_parts = [str(metrics.get(str(f), "") or "").strip().lower() for f in tier_fields]
        composite_key = sep.join(p for p in key_parts if p)

        tiers: dict[str, Any] = config.get("tiers") or {}
        lower_tier_map = {str(k).strip().lower(): (str(k), v) for k, v in tiers.items() if isinstance(v, dict)}
        default_tier_name = str(config.get("default_tier") or "default").strip().lower()

        matched_key = ""
        tier_rates: dict[str, Any] = {}
        if composite_key and composite_key in lower_tier_map:
            matched_key, tier_rates = lower_tier_map[composite_key]
        elif default_tier_name in lower_tier_map:
            matched_key, tier_rates = lower_tier_map[default_tier_name]
        elif "default" in lower_tier_map:
            matched_key, tier_rates = lower_tier_map["default"]
        elif lower_tier_map:
            matched_key, tier_rates = next(iter(lower_tier_map.values()))

        # Build formula variables: model baseline prices < global config rates < matched tier rates < extracted metrics
        variables: dict[str, Any] = {}
        variables.update(model_prices)
        if isinstance(config.get("rates"), dict):
            variables.update(config["rates"])
        variables.update(tier_rates)
        variables.update(metrics)
        variables["matched_tier"] = matched_key

        formula = str(config.get("formula") or "").strip()
        if formula:
            base = eval_billing_formula(formula, variables)
            formula_used = formula
        else:
            # Default composite sum for tiered matrix if formula omitted
            base = (
                _num(tier_rates.get("base_fee", 0.0))
                + _num(metrics.get("image_count", 0)) * _num(tier_rates.get("unit_price", tier_rates.get("price_per_image", 0.0)))
                + _num(metrics.get("duration_sec", 0)) * _num(tier_rates.get("price_per_sec", 0.0))
                + (_num(metrics.get("duration_sec", 0)) / 60.0) * _num(tier_rates.get("price_per_minute", 0.0))
                + (_num(metrics.get("char_count", 0)) / 10_000.0) * _num(tier_rates.get("price_per_10k_chars", 0.0))
                + (_num(metrics.get("prompt_tokens", 0)) / 1_000_000.0) * _num(tier_rates.get("price_per_1m_in", 0.0))
                + (_num(metrics.get("completion_tokens", 0)) / 1_000_000.0) * _num(tier_rates.get("price_per_1m_out", 0.0))
                + (_num(metrics.get("total_tokens", 0)) / 1_000_000.0) * _num(tier_rates.get("price_per_1m_tokens", 0.0))
            )
            formula_used = "default_matrix_composite"

        min_charge = max(0.0, _num(config.get("min_charge_cny", 0.0)))
        if base > 0 and min_charge > 0:
            base = max(base, min_charge)

        return BillingRuleResult(
            base_cost_cny=round(base, 6),
            plugin_name=self.name,
            billing_mode=billing_mode,
            extracted_metrics=metrics,
            matched_tier=matched_key,
            formula_used=formula_used,
            detail=f"矩阵计费[{matched_key or 'default'}]：¥{base:.6f}",
            extracted_sources=extracted_sources,
        )


class CustomFormulaBillingPlugin(BaseBillingRulePlugin):
    """纯声明式字段提取 + 安全 AST 公式计费插件。"""

    name = "custom_formula"
    title = "自定义提取字段与公式计费（AST 安全沙箱）"
    description = "通过 extractors 从请求/响应/WS 中任意提取字段，搭配 rates 单价表与安全数学公式灵活核算任意厂商账单。"
    supported_modes = ["custom_formula", "plugin"]
    default_config = {
        "extractors": {
            "duration_sec": ["response.duration|float", "request.duration|float", "ctx.duration_sec|float", 0.0],
            "total_tokens": ["response.usage.total_tokens|int", "ctx.total_tokens|int", 0],
        },
        "rates": {"price_per_sec": 0.12, "price_per_1m_tokens": 15.0, "base_fee": 0.0},
        "formula": "base_fee + duration_sec * price_per_sec + (total_tokens / 1000000) * price_per_1m_tokens",
    }
    config_schema = [
        {"key": "extractors", "label": "计费字段提取规则 (JSON)", "type": "json", "description": "映射变量名到提取路径链，如 request.resolution|lower"},
        {"key": "rates", "label": "自定义单价常量 (JSON)", "type": "json", "description": "在公式中直接引用的单价变量字典"},
        {"key": "formula", "label": "计费公式（CNY）", "type": "string", "description": "支持 + - * / min max round ceil floor 及条件表达式"},
    ]

    def validate_config(self, config: dict[str, Any], billing_mode: str) -> dict[str, Any]:
        super().validate_config(config, billing_mode)
        formula = str(config.get("formula") or "").strip()
        if not formula:
            raise ValueError("custom_formula 模式必须填写 formula 计费公式")
        validate_billing_formula(formula)
        return config

    def calculate(
        self,
        *,
        billing_mode: str,
        config: dict[str, Any],
        sources: dict[str, Any],
        model_prices: dict[str, float],
    ) -> BillingRuleResult:
        metrics, extracted_sources = extract_billing_metrics_with_sources(
            _merge_extractors(billing_mode, config.get("extractors")), sources
        )
        prompt_t = _num(metrics.get("prompt_tokens", 0))
        comp_t = _num(metrics.get("completion_tokens", 0))
        if _num(metrics.get("total_tokens", 0)) <= 0 and (prompt_t + comp_t) > 0:
            metrics["total_tokens"] = int(prompt_t + comp_t)
            extracted_sources["total_tokens"] = "derived:prompt_tokens+completion_tokens"

        variables: dict[str, Any] = {}
        variables.update(model_prices)
        if isinstance(config.get("rates"), dict):
            variables.update(config["rates"])
        variables.update(metrics)

        formula = str(config.get("formula") or "").strip()
        base = eval_billing_formula(formula, variables)
        min_charge = max(0.0, _num(config.get("min_charge_cny", 0.0)))
        if base > 0 and min_charge > 0:
            base = max(base, min_charge)

        return BillingRuleResult(
            base_cost_cny=round(base, 6),
            plugin_name=self.name,
            billing_mode=billing_mode,
            extracted_metrics=metrics,
            formula_used=formula,
            detail=f"自定义公式计费：¥{base:.6f}",
            extracted_sources=extracted_sources,
        )


class RealtimeWebSocketBillingPlugin(BaseBillingRulePlugin):
    """WebSocket 实时语音/多模态双轨计费插件（文本 Token + 音频 Token + 连接/语音时长）。"""

    name = "realtime_ws"
    title = "Realtime WebSocket 双轨计费（音频/文本 Token + 时长）"
    description = "面向 /v1/realtime 全双工语音会话：同时支持输入/输出文本 Token、输入/输出音频 Token、缓存命中以及按分钟音频/连接时长计费。"
    supported_modes = ["realtime_ws", "plugin"]
    default_config = {
        "price_text_in_per_1m": 35.0,
        "price_text_out_per_1m": 140.0,
        "price_audio_in_per_1m": 280.0,
        "price_audio_out_per_1m": 560.0,
        "price_cache_hit_per_1m": 17.5,
        "price_per_minute": 0.0,
    }
    config_schema = [
        {"key": "price_text_in_per_1m", "label": "文本输入单价 (元/1M)", "type": "number"},
        {"key": "price_text_out_per_1m", "label": "文本输出单价 (元/1M)", "type": "number"},
        {"key": "price_audio_in_per_1m", "label": "音频输入单价 (元/1M)", "type": "number"},
        {"key": "price_audio_out_per_1m", "label": "音频输出单价 (元/1M)", "type": "number"},
        {"key": "price_cache_hit_per_1m", "label": "缓存命中单价 (元/1M)", "type": "number"},
        {"key": "price_per_minute", "label": "附加连接时长单价 (元/分钟)", "type": "number"},
    ]

    def validate_config(self, config: dict[str, Any], billing_mode: str) -> dict[str, Any]:
        super().validate_config(config, billing_mode)
        for field_k in (
            "price_text_in_per_1m",
            "price_text_out_per_1m",
            "price_audio_in_per_1m",
            "price_audio_out_per_1m",
            "price_cache_hit_per_1m",
            "price_per_minute",
        ):
            if field_k in config and _num(config[field_k], -1.0) < 0:
                raise ValueError(f"{field_k} 不能为负数")
        return config

    def calculate(
        self,
        *,
        billing_mode: str,
        config: dict[str, Any],
        sources: dict[str, Any],
        model_prices: dict[str, float],
    ) -> BillingRuleResult:
        metrics, extracted_sources = extract_billing_metrics_with_sources(
            _merge_extractors("realtime_ws", config.get("extractors")), sources
        )
        in_text = max(0.0, _num(metrics.get("input_text_tokens", 0)))
        out_text = max(0.0, _num(metrics.get("output_text_tokens", 0)))
        in_audio = max(0.0, _num(metrics.get("input_audio_tokens", 0)))
        out_audio = max(0.0, _num(metrics.get("output_audio_tokens", 0)))
        cached = max(0.0, _num(metrics.get("cached_tokens", 0)))
        explicit_cached_text = max(0.0, _num(metrics.get("cached_text_tokens", 0)))
        explicit_cached_audio = max(0.0, _num(metrics.get("cached_audio_tokens", 0)))
        duration_sec = max(0.0, _num(metrics.get("duration_sec", 0.0)))

        p_tin = max(0.0, _num(config.get("price_text_in_per_1m", model_prices.get("price_in_per_1m", 0.0))))
        p_tout = max(0.0, _num(config.get("price_text_out_per_1m", model_prices.get("price_out_per_1m", 0.0))))
        p_ain = max(0.0, _num(config.get("price_audio_in_per_1m", p_tin)))
        p_aout = max(0.0, _num(config.get("price_audio_out_per_1m", p_tout)))
        p_cache = max(0.0, _num(config.get("price_cache_hit_per_1m", model_prices.get("price_cache_hit_per_1m", 0.0))))
        p_audio_cache = max(0.0, _num(config.get("price_audio_cache_hit_per_1m", p_cache)))
        p_min = max(0.0, _num(config.get("price_per_minute", 0.0)))

        # B-07: Split cached tokens cleanly across text & audio inputs so cached audio is never double-billed
        if explicit_cached_text > 0.0 or explicit_cached_audio > 0.0:
            cached_text = min(explicit_cached_text, in_text)
            cached_audio = min(explicit_cached_audio, in_audio)
        else:
            total_cached = min(cached, in_text + in_audio)
            cached_text = min(total_cached, in_text)
            cached_audio = min(max(0.0, total_cached - cached_text), in_audio)
        billable_text_in = max(0.0, in_text - cached_text)
        billable_audio_in = max(0.0, in_audio - cached_audio)

        formula = str(config.get("formula") or "").strip()
        if formula:
            variables = {
                **model_prices,
                **config,
                **metrics,
                "cached_text_tokens": cached_text,
                "cached_audio_tokens": cached_audio,
                "billable_text_in_tokens": billable_text_in,
                "billable_audio_in_tokens": billable_audio_in,
                "price_text_in_per_1m": p_tin,
                "price_text_out_per_1m": p_tout,
                "price_audio_in_per_1m": p_ain,
                "price_audio_out_per_1m": p_aout,
                "price_cache_hit_per_1m": p_cache,
                "price_audio_cache_hit_per_1m": p_audio_cache,
                "price_per_minute": p_min,
            }
            base = eval_billing_formula(formula, variables)
            formula_used = formula
        else:
            base = (
                (billable_text_in / 1_000_000.0) * p_tin
                + (cached_text / 1_000_000.0) * p_cache
                + (out_text / 1_000_000.0) * p_tout
                + (billable_audio_in / 1_000_000.0) * p_ain
                + (cached_audio / 1_000_000.0) * p_audio_cache
                + (out_audio / 1_000_000.0) * p_aout
                + (duration_sec / 60.0) * p_min
            )
            formula_used = "realtime_ws_dual_track"

        return BillingRuleResult(
            base_cost_cny=round(base, 6),
            plugin_name=self.name,
            billing_mode=billing_mode,
            extracted_metrics=metrics,
            formula_used=formula_used,
            detail=(
                f"Realtime WS：文本({int(in_text)}/{int(out_text)}) "
                f"音频({int(in_audio)}/{int(out_audio)}) 时长({duration_sec:.1f}s) → ¥{base:.6f}"
            ),
            extracted_sources=extracted_sources,
        )


# Ready-to-use vendor/modality templates exposed to the Admin Console UI
BILLING_RULE_PRESETS: list[dict[str, Any]] = [
    {
        "id": "tencent_video_res_token",
        "name": "腾讯混元视频（分辨率 + Token 复合单价）",
        "category": "视频生成",
        "billing_mode": "tiered_matrix",
        "description": "按视频分辨率（720p / 1080p）查单价矩阵，同时结合生成时长与视频 Token 数进行复合计费。",
        "billing_config": {
            "plugin": "tiered_matrix",
            "tier_fields": ["resolution"],
            "default_tier": "720p",
            "extractors": {
                "resolution": ["response.video_meta.resolution|lower", "response.resolution|lower", "request.resolution|lower", "720p"],
                "duration_sec": ["response.video_meta.duration|float", "response.duration|float", "request.duration|float", 5.0],
                "video_tokens": ["response.usage.video_tokens|int", "response.usage.total_tokens|int", "ctx.total_tokens|int", 0],
            },
            "tiers": {
                "720p": {"price_per_sec": 0.12, "price_per_1m_video_tokens": 18.0, "base_fee": 0.0},
                "1080p": {"price_per_sec": 0.24, "price_per_1m_video_tokens": 36.0, "base_fee": 0.05},
            },
            "formula": "base_fee + duration_sec * price_per_sec + (video_tokens / 1000000) * price_per_1m_video_tokens",
        },
        "sample_input": {
            "request": {"resolution": "1080p", "duration": 5},
            "response": {"video_meta": {"resolution": "1080p", "duration": 5}, "usage": {"video_tokens": 250000}},
        },
    },
    {
        "id": "image_size_quality_matrix",
        "name": "文生图（按张 + 分辨率/质量矩阵）",
        "category": "图像生成",
        "billing_mode": "tiered_matrix",
        "description": "针对 DALL-E 3 / Flux / Wanx 等模型，按 size:quality 组合查表计费，自动提取实际出图张数。",
        "billing_config": {
            "plugin": "tiered_matrix",
            "tier_fields": ["resolution", "quality"],
            "tier_separator": ":",
            "default_tier": "1024x1024:standard",
            "extractors": {
                "image_count": ["response.data|len", "request.n|int", "ctx.image_count|int", 1],
                "resolution": ["request.size|lower", "ctx.resolution|lower", "1024x1024"],
                "quality": ["request.quality|lower", "ctx.quality|lower", "standard"],
            },
            "tiers": {
                "1024x1024:standard": {"unit_price": 0.28},
                "1024x1024:hd": {"unit_price": 0.56},
                "1792x1024:hd": {"unit_price": 0.84},
            },
            "formula": "image_count * unit_price",
        },
        "sample_input": {
            "request": {"size": "1024x1024", "quality": "hd", "n": 2},
            "response": {"data": [{"b64_json": "..."}, {"b64_json": "..."}]},
        },
    },
    {
        "id": "image_flat_per_image",
        "name": "文生图（固定按张计费）",
        "category": "图像生成",
        "billing_mode": "per_image",
        "description": "每生成一张图片收取固定单价，自动识别 response.data 数量或 request.n。",
        "billing_config": {"unit_price": 0.14, "min_charge_cny": 0.0},
        "sample_input": {"request": {"n": 2, "size": "1024x1024"}, "response": {"data": [{}, {}]}},
    },
    {
        "id": "tts_per_10k_chars",
        "name": "TTS 语音合成（按万字符计费）",
        "category": "语音合成",
        "billing_mode": "per_10k_chars",
        "description": "自动提取 /v1/audio/speech 的 input 字符长度并按每 10,000 字符单价折算。",
        "billing_config": {"unit_price": 1.2, "min_charge_cny": 0.0},
        "sample_input": {"request": {"input": "你好，欢迎使用 OmniGate 企业级多模态网关！" * 25}},
    },
    {
        "id": "stt_per_minute",
        "name": "Whisper / ASR 语音转写（按分钟计费）",
        "category": "语音识别",
        "billing_mode": "per_minute",
        "description": "优先提取响应 duration 字段，缺失时自动解析上传 WAV 文件头获取精确音频秒数。",
        "billing_config": {"unit_price": 0.045, "round_up_seconds": 1},
        "sample_input": {"response": {"text": "测试转写文本", "duration": 62.3}},
    },
    {
        "id": "realtime_voice_ws",
        "name": "Realtime WebSocket 实时语音（音频/文本 Token + 时长）",
        "category": "实时语音",
        "billing_mode": "realtime_ws",
        "description": "面向 /v1/realtime 长连接：按 response.done 增量结算文本/音频 Token，并支持叠加每分钟连接费。",
        "billing_config": {
            "price_text_in_per_1m": 35.0,
            "price_text_out_per_1m": 140.0,
            "price_audio_in_per_1m": 280.0,
            "price_audio_out_per_1m": 560.0,
            "price_cache_hit_per_1m": 17.5,
            "price_per_minute": 0.06,
        },
        "sample_input": {
            "ws": {
                "input_text_tokens": 500,
                "output_text_tokens": 200,
                "input_audio_tokens": 1800,
                "output_audio_tokens": 2400,
                "duration_sec": 30.0,
            }
        },
    },
]


class BillingRuleRegistry:
    """Registry holding built-in and hot-reloaded external BaseBillingRulePlugin instances."""

    def __init__(self) -> None:
        self._plugins: dict[str, BaseBillingRulePlugin] = {}
        self._external_names: set[str] = set()
        self._register_builtins()

    def _register_builtins(self) -> None:
        for plugin in (
            StandardMultimodalBillingPlugin(),
            TieredMatrixBillingPlugin(),
            CustomFormulaBillingPlugin(),
            RealtimeWebSocketBillingPlugin(),
        ):
            self.register(plugin, external=False)

    def register(self, plugin: BaseBillingRulePlugin, *, external: bool = False) -> None:
        if not plugin.name:
            raise ValueError("Billing rule plugin must define a non-empty name")
        if external and plugin.name in self._plugins and plugin.name not in self._external_names:
            raise ValueError(f"计费插件名 '{plugin.name}' 与内置计费插件冲突，禁止覆盖")
        self._plugins[plugin.name] = plugin
        if external:
            self._external_names.add(plugin.name)
        else:
            self._external_names.discard(plugin.name)

    def unregister_external(self) -> None:
        for name in list(self._external_names):
            self._plugins.pop(name, None)
        self._external_names.clear()

    def get(self, name: str) -> BaseBillingRulePlugin | None:
        return self._plugins.get((name or "").strip())

    def is_external(self, name: str) -> bool:
        return name in self._external_names

    def list_plugins(self) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for p in self._plugins.values():
            out.append(
                {
                    "name": p.name,
                    "title": p.title or p.name,
                    "description": p.description or "",
                    "supported_modes": list(p.supported_modes or []),
                    "default_config": copy.deepcopy(p.default_config or {}),
                    "config_schema": copy.deepcopy(p.config_schema or []),
                    "external": p.name in self._external_names,
                }
            )
        return out

    def resolve_plugin(self, billing_mode: str, config: dict[str, Any]) -> BaseBillingRulePlugin:
        explicit = str((config or {}).get("plugin") or "").strip()
        if explicit:
            plug = self.get(explicit)
            if plug is None:
                raise ValueError(f"未找到指定的计费规则插件：'{explicit}'")
            return plug
        if billing_mode in {"per_image", "per_10k_chars", "per_minute", "per_request"}:
            return self._plugins["standard_multimodal"]
        if billing_mode == "tiered_matrix":
            return self._plugins["tiered_matrix"]
        if billing_mode == "custom_formula":
            return self._plugins["custom_formula"]
        if billing_mode == "realtime_ws":
            return self._plugins["realtime_ws"]
        if billing_mode == "plugin":
            raise ValueError("billing_mode='plugin' 时必须在 billing_config.plugin 中指定已注册的计费插件名称")
        raise ValueError(f"不支持的计费模式：{billing_mode}")


billing_rule_registry = BillingRuleRegistry()


def register_billing_rule_plugin(plugin: BaseBillingRulePlugin, *, external: bool = True) -> None:
    """Public helper for external plugins to register a custom billing rule plugin."""
    billing_rule_registry.register(plugin, external=external)


def parse_billing_config(raw: str | dict[str, Any] | None) -> dict[str, Any]:
    if isinstance(raw, dict):
        return copy.deepcopy(raw)
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                return parsed
        except json.JSONDecodeError:
            return {}
    return {}


def validate_billing_config(billing_mode: str | None, billing_config: dict[str, Any] | None) -> tuple[str, dict[str, Any]]:
    mode = (billing_mode or "token").strip().lower() or "token"
    if mode not in VALID_BILLING_MODES:
        raise ValueError(f"不支持的 billing_mode='{mode}'，可选值：{sorted(VALID_BILLING_MODES)}")
    cfg = copy.deepcopy(billing_config) if isinstance(billing_config, dict) else {}
    if mode == "token":
        # Even in token mode, allow optional formula/plugin override if explicitly requested
        if cfg.get("plugin"):
            plug = billing_rule_registry.resolve_plugin("plugin", cfg)
            cfg = plug.validate_config(cfg, mode)
        elif cfg.get("formula"):
            validate_billing_formula(str(cfg["formula"]))
        return mode, cfg
    plug = billing_rule_registry.resolve_plugin(mode, cfg)
    cfg = plug.validate_config(cfg, mode)
    return mode, cfg


def evaluate_billing_rule(
    *,
    billing_mode: str,
    billing_config: dict[str, Any],
    sources: dict[str, Any],
    model_prices: dict[str, float],
) -> BillingRuleResult:
    plug = billing_rule_registry.resolve_plugin(billing_mode, billing_config)
    return plug.calculate(
        billing_mode=billing_mode,
        config=billing_config,
        sources=sources,
        model_prices=model_prices,
    )
