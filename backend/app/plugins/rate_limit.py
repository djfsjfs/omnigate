from __future__ import annotations

from typing import Any

from app.core.plugin_engine import BasePlugin, PluginBlockError, PluginContext
from app.core.security import hash_app_key, is_hashed_app_key
from app.core.storage import RateLimitBackend, create_rate_limit_backend


def _canonical_bucket_key(api_key: str | None) -> str:
    raw = (api_key or "").strip()
    if not raw or raw == "anonymous":
        return "anonymous"
    if is_hashed_app_key(raw) or "::model::" in raw:
        return raw
    return f"sha256:{hash_app_key(raw)}"


def _estimate_messages_tokens(messages: list[dict[str, Any]]) -> int:
    """快速估算请求输入 Token 数（用于 before_request 预占，响应后按真实用量校准）"""
    total = 8
    for msg in messages or []:
        content = msg.get("content", "")
        if isinstance(content, list):
            text = " ".join(str(part.get("text", "")) for part in content if isinstance(part, dict))
        else:
            text = str(content or "")
        # 中文按约 1.5 字/tok，英文按约 4 字符/tok 粗估
        cjk = sum(1 for ch in text if "\u4e00" <= ch <= "\u9fff")
        other = len(text) - cjk
        total += max(1, int(cjk * 0.7 + other * 0.25)) + 4
    return total


class RateLimitPlugin(BasePlugin):
    name = "rate_limit"
    title = "滑动窗口限流（RPM / TPM）"
    file_path = "app/plugins/rate_limit.py"
    description = "基于滑动窗口对每个应用同时支持 RPM（每分钟请求数）与 TPM（每分钟 Token 数）双维度限流，0 表示该维度不限。"
    default_priority = 20
    phase = "pre"
    stage = "rate_guard"
    default_fail_mode = "closed"
    default_enabled = True
    hooks = ["before_request", "after_response", "on_error"]
    default_error_code = "rate_limit_exceeded"
    default_error_message = "请求频率（RPM）或 Token 用量（TPM）触发限流，请稍后重试"
    default_config = {
        "window_seconds": 60,
        "burst_factor": 1.0,
        "enable_rpm": True,
        "enable_tpm": True,
        "default_rpm": 0,
        "default_tpm": 0,
    }
    config_schema = [
        {
            "key": "enable_rpm",
            "label": "启用 RPM 限流",
            "type": "boolean",
            "description": "全局控制是否启用每分钟请求次数（RPM）限流。",
        },
        {
            "key": "enable_tpm",
            "label": "启用 TPM 限流",
            "type": "boolean",
            "description": "全局控制是否启用每分钟 Token 消耗量（TPM）限流。",
        },
        {
            "key": "window_seconds",
            "label": "统计窗口时长",
            "type": "integer",
            "unit": "秒",
            "min": 10,
            "max": 3600,
            "step": 10,
            "description": "滑动时间窗口长度，默认 60 秒（按分钟统计）。",
        },
        {
            "key": "burst_factor",
            "label": "突发弹性系数",
            "type": "number",
            "unit": "倍",
            "min": 0.5,
            "max": 5.0,
            "step": 0.1,
            "description": "实际放行上限 = 模型授权配额 × 该系数，1.0 表示严格按配额限流。",
        },
        {
            "key": "default_rpm",
            "label": "未配置模型默认 RPM",
            "type": "integer",
            "unit": "次/分",
            "min": 0,
            "max": 10000,
            "step": 10,
            "description": "当某模型的授权未单独配置 RPM 时的兜底上限，0 表示不限。",
        },
        {
            "key": "default_tpm",
            "label": "未配置模型默认 TPM",
            "type": "integer",
            "unit": "tok/分",
            "min": 0,
            "max": 10000000,
            "step": 10000,
            "description": "当某模型的授权未单独配置 TPM 时的兜底上限，0 表示不限。",
        },
    ]

    def __init__(self, backend: RateLimitBackend | None = None) -> None:
        self._backend: RateLimitBackend = backend or create_rate_limit_backend()

    def set_backend(self, backend: RateLimitBackend) -> None:
        self._backend = backend

    def reset(self) -> None:
        self._backend.reset_sync()

    def get_usage(self, api_key: str, window_sec: int = 60) -> tuple[int, int]:
        """返回指定应用在当前滑动窗口内的 (已用请求数, 已用 Token 数)"""
        return self._backend.get_usage_sync(_canonical_bucket_key(api_key), window_sec)

    def get_model_usage(self, api_key: str, model_name: str, window_sec: int = 60) -> tuple[int, int]:
        """返回指定 (应用, 模型) 在当前滑动窗口内的 (已用请求数, 已用 Token 数)"""
        bucket = f"{_canonical_bucket_key(api_key)}::model::{model_name}"
        return self.get_usage(bucket, window_sec)

    async def before_request(self, ctx: PluginContext, config: dict[str, Any]) -> str | None:
        if ctx.extra_params.get("_is_shadow"):
            return "限流跳过（影子流量对比请求）"
        window_sec = max(1, int(config.get("window_seconds") or 60))
        burst = max(0.1, float(config.get("burst_factor") or 1.0))
        enable_rpm = bool(config.get("enable_rpm", True))
        enable_tpm = bool(config.get("enable_tpm", True))
        default_rpm = max(0, int(config.get("default_rpm", 0) or 0))
        default_tpm = max(0, int(config.get("default_tpm", 0) or 0))

        key = _canonical_bucket_key(ctx.key_record.key_value if ctx.key_record is not None else ctx.api_key)
        grant = ctx.model_grant
        model_bucket = f"{key}::model::{ctx.logical_model}"

        # Per-model grant limit takes priority; falls back to plugin default / legacy app limit
        rpm_override = grant.rpm_limit_override if grant is not None else None
        if rpm_override is not None:
            rpm_bucket = model_bucket
            base_rpm = rpm_override
            rpm_tag = f"模型「{ctx.logical_model}」"
        elif default_rpm > 0:
            rpm_bucket = model_bucket
            base_rpm = default_rpm
            rpm_tag = f"模型「{ctx.logical_model}」默认 "
        else:
            rpm_bucket = key
            base_rpm = ctx.key_record.rpm_limit if ctx.key_record else 0
            rpm_tag = ""

        tpm_override = grant.tpm_limit_override if grant is not None else None
        if tpm_override is not None:
            tpm_bucket = model_bucket
            base_tpm = tpm_override
            tpm_tag = f"模型「{ctx.logical_model}」"
        elif default_tpm > 0:
            tpm_bucket = model_bucket
            base_tpm = default_tpm
            tpm_tag = f"模型「{ctx.logical_model}」默认 "
        else:
            tpm_bucket = key
            base_tpm = ctx.key_record.tpm_limit if ctx.key_record else 0
            tpm_tag = ""

        max_rpm = max(1, int(base_rpm * burst)) if (enable_rpm and base_rpm > 0) else 0
        max_tpm = max(1, int(base_tpm * burst)) if (enable_tpm and base_tpm > 0) else 0

        est_tokens = _estimate_messages_tokens(ctx.messages)
        allowed, reject_kind, cur_rpm, cur_tpm = await self._backend.check_and_reserve(
            rpm_bucket=rpm_bucket,
            tpm_bucket=tpm_bucket,
            max_rpm=max_rpm,
            max_tpm=max_tpm,
            est_tokens=est_tokens,
            window_sec=window_sec,
            request_id=ctx.request_id,
        )

        if not allowed and reject_kind == "rpm":
            raise PluginBlockError(
                429,
                "rpm_limit_exceeded",
                f"触发{rpm_tag}RPM 限流：{cur_rpm}/{max_rpm} 次/{window_sec}s，请稍后重试",
                self.name,
            )
        if not allowed and reject_kind == "tpm":
            raise PluginBlockError(
                429,
                "tpm_limit_exceeded",
                f"触发{tpm_tag}TPM 限流：{cur_tpm}+{est_tokens}/{max_tpm} tokens/{window_sec}s，请稍后重试",
                self.name,
            )

        ctx.rate_limit_tpm_bucket = tpm_bucket
        ctx.rate_limit_tpm_req_id = ctx.request_id

        parts: list[str] = []
        if max_rpm > 0:
            parts.append(f"{rpm_tag}RPM {cur_rpm}/{max_rpm}")
        else:
            parts.append(f"{rpm_tag}RPM 不限")
        if max_tpm > 0:
            parts.append(f"{tpm_tag}TPM {cur_tpm}/{max_tpm}")
        else:
            parts.append(f"{tpm_tag}TPM 不限")
        return f"限流放行（{self._backend.backend_name}）：{' · '.join(parts)}（窗口 {window_sec}s）"

    async def enforce_rerouted_model_limit(self, ctx: PluginContext) -> None:
        """Enforce target model's per-model RPM/TPM overrides when context_guard or router_fallback rewrites ctx.logical_model."""
        if ctx.extra_params.get("_is_shadow") or ctx.extra_params.get("_is_dry_run"):
            return
        from app.core.plugin_engine import plugin_manager as _pm

        active_rl = next((r for r in _pm.resolve_active(ctx.api_key, phase="pre") if r.plugin.name == self.name), None)
        if active_rl is None:
            return
        config = active_rl.config or {}
        grant = ctx.model_grant
        rpm_override = grant.rpm_limit_override if grant is not None else None
        tpm_override = grant.tpm_limit_override if grant is not None else None
        default_rpm = int(config.get("default_rpm", 0) or 0)
        default_tpm = int(config.get("default_tpm", 0) or 0)

        key = _canonical_bucket_key(ctx.key_record.key_value if ctx.key_record is not None else ctx.api_key)
        model_bucket = f"{key}::model::{ctx.logical_model}"

        window_sec = max(1, int(config.get("window_seconds") or 60))
        burst = max(0.1, float(config.get("burst_factor") or 1.0))
        enable_rpm = bool(config.get("enable_rpm", True))
        enable_tpm = bool(config.get("enable_tpm", True))

        # Resolve RPM and TPM buckets independently so partial grant override (RPM only) never drops app-level TPM
        has_model_rpm = rpm_override is not None or default_rpm > 0
        has_model_tpm = tpm_override is not None or default_tpm > 0
        rpm_bucket = model_bucket if has_model_rpm else key
        base_rpm = (rpm_override if rpm_override is not None else default_rpm) if has_model_rpm else 0
        tpm_bucket = model_bucket if has_model_tpm else key
        app_tpm = int(ctx.key_record.tpm_limit or 0) if ctx.key_record is not None else 0
        base_tpm = (tpm_override if tpm_override is not None else default_tpm) if has_model_tpm else app_tpm

        prev_bucket = ctx.rate_limit_tpm_bucket
        if prev_bucket == model_bucket and has_model_tpm:
            return
        switching_tpm_bucket = bool(prev_bucket) and (tpm_bucket != prev_bucket)
        if not has_model_rpm and not switching_tpm_bucket:
            return

        max_rpm = max(1, int(base_rpm * burst)) if (enable_rpm and base_rpm > 0) else 0
        max_tpm = max(1, int(base_tpm * burst)) if (enable_tpm and (switching_tpm_bucket or has_model_tpm) and tpm_bucket != prev_bucket and base_tpm > 0) else 0

        est_tokens = _estimate_messages_tokens(ctx.messages)
        reroute_req_id = f"{ctx.request_id}_reroute"
        if max_rpm > 0 or max_tpm > 0:
            allowed, reject_kind, cur_rpm, cur_tpm = await self._backend.check_and_reserve(
                rpm_bucket=rpm_bucket if max_rpm > 0 else "",
                tpm_bucket=tpm_bucket if max_tpm > 0 else "",
                max_rpm=max_rpm,
                max_tpm=max_tpm,
                est_tokens=est_tokens if max_tpm > 0 else 0,
                window_sec=window_sec,
                request_id=reroute_req_id,
            )
            if not allowed and reject_kind == "rpm":
                raise PluginBlockError(
                    429,
                    "rpm_limit_exceeded",
                    f"触发改道目标模型「{ctx.logical_model}」RPM 限流：{cur_rpm}/{max_rpm} 次/{window_sec}s，请稍后重试",
                    self.name,
                )
            if not allowed and reject_kind == "tpm":
                raise PluginBlockError(
                    429,
                    "tpm_limit_exceeded",
                    f"触发改道目标模型「{ctx.logical_model}」TPM 限流：{cur_tpm}+{est_tokens}/{max_tpm} tokens/{window_sec}s，请稍后重试",
                    self.name,
                )
        # Refund superseded pre-reroute TPM reservation whenever switching TPM bucket (including model -> app fallback)
        if switching_tpm_bucket or (has_model_tpm and prev_bucket != tpm_bucket):
            prev_req_id = ctx.rate_limit_tpm_req_id or ctx.request_id
            if prev_bucket and prev_bucket != tpm_bucket:
                await self._backend.reconcile_tpm(
                    bucket=prev_bucket,
                    request_id=prev_req_id,
                    actual_tokens=0,
                    window_sec=window_sec,
                )
            ctx.rate_limit_tpm_bucket = tpm_bucket
            ctx.rate_limit_tpm_req_id = reroute_req_id if max_tpm > 0 else ctx.request_id

    async def after_response(self, ctx: PluginContext, config: dict[str, Any]) -> str | None:
        if ctx.extra_params.get("_is_shadow"):
            return None
        bucket = ctx.rate_limit_tpm_bucket or _canonical_bucket_key(
            ctx.key_record.key_value if ctx.key_record is not None else ctx.api_key
        )
        req_id = ctx.rate_limit_tpm_req_id or ctx.request_id
        window_sec = max(1, int(config.get("window_seconds") or 60))
        actual_tokens = 0 if ctx.cache_hit else max(0, ctx.prompt_tokens + ctx.completion_tokens)
        await self._backend.reconcile_tpm(
            bucket=bucket,
            request_id=req_id,
            actual_tokens=actual_tokens,
            window_sec=window_sec,
        )
        return None

    async def on_error(self, ctx: PluginContext, error: Exception, config: dict[str, Any]) -> str | None:
        if ctx.extra_params.get("_is_shadow"):
            return None
        bucket = ctx.rate_limit_tpm_bucket or _canonical_bucket_key(
            ctx.key_record.key_value if ctx.key_record is not None else ctx.api_key
        )
        req_id = ctx.rate_limit_tpm_req_id or ctx.request_id
        window_sec = max(1, int(config.get("window_seconds") or 60))
        actual_tokens = max(0, int(ctx.prompt_tokens or 0) + int(ctx.completion_tokens or 0))
        await self._backend.reconcile_tpm(
            bucket=bucket,
            request_id=req_id,
            actual_tokens=actual_tokens,
            window_sec=window_sec,
        )
        return None
