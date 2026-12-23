from __future__ import annotations

import copy
import json
import time
import uuid
from abc import ABC
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.security import decrypt_secret
from app.db.models import KeyPluginOverride, PluginConfig, Provider, ProviderApiKey, ProviderModel, VirtualKey


@dataclass
class RouteCandidate:
    """一次具体的执行候选：(供应商 + 模型配置 + 具体选中的 API Key)"""

    provider: Provider
    provider_model: ProviderModel
    api_key_record: ProviderApiKey | None
    binding_mode: str  # bound | pool_auto | fallback_pool

    @property
    def key_label(self) -> str:
        return self.api_key_record.label if self.api_key_record else "免Key"

    @property
    def api_key_secret(self) -> str:
        return decrypt_secret(self.api_key_record.api_key) if self.api_key_record else ""

    @property
    def display_target(self) -> str:
        return f"{self.provider.name} [{self.key_label}]"


class PluginBlockError(Exception):
    """Fail-Closed 插件主动拦截请求时抛出"""

    def __init__(self, status_code: int, error_code: str, message: str, plugin_name: str) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.error_code = error_code
        self.message = message
        self.plugin_name = plugin_name


@dataclass
class PluginTraceItem:
    plugin: str
    priority: int
    phase: str
    status: str  # ok | warn | error | skipped
    detail: str
    duration_ms: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "plugin": self.plugin,
            "priority": self.priority,
            "phase": self.phase,
            "status": self.status,
            "detail": self.detail,
            "duration_ms": round(self.duration_ms, 2),
        }


@dataclass
class PluginContext:
    """贯穿一次代理请求完整生命周期的共享上下文"""

    api_key: str
    logical_model: str
    messages: list[dict[str, Any]]
    stream: bool = False
    temperature: float | None = None
    max_tokens: int | None = None
    extra_params: dict[str, Any] = field(default_factory=dict)
    simulate_429: bool = False
    client_ip: str = ""
    caller_user: str = ""
    caller_trace_id: str = ""
    db: AsyncSession | None = None

    request_id: str = field(default_factory=lambda: f"req_{uuid.uuid4().hex[:12]}")
    started_at: float = field(default_factory=time.monotonic)
    original_messages: list[dict[str, Any]] = field(default_factory=list)

    key_record: VirtualKey | None = None
    model_grant: Any = None
    rate_limit_tpm_bucket: str = ""
    reserved_budget_cny: float = 0.0
    pii_map: dict[str, str] = field(default_factory=dict)
    pii_hit: bool = False
    pii_stream_buffers: dict[str, str] = field(default_factory=dict)
    output_guard_buffers: dict[str, str] = field(default_factory=dict)
    output_guard_hit: bool = False
    concurrency_acquired: bool = False

    route_candidates: list[RouteCandidate] = field(default_factory=list)
    selected_candidate: RouteCandidate | None = None
    fallback_triggered: bool = False
    fallback_reason: str = ""

    cache_hit: bool = False
    short_circuit_text: str | None = None

    status_code: int = 200
    raw_response_text: str = ""
    response_text: str = ""
    response_reasoning: str = ""
    response_tool_calls: list[dict[str, Any]] = field(default_factory=list)
    finish_reason: str = "stop"
    prompt_tokens: int = 0
    cached_tokens: int = 0
    cache_write_tokens: int = 0
    completion_tokens: int = 0
    cost_cny: float = 0.0
    ttft_ms: int = 0
    total_ms: int = 0

    tags: list[str] = field(default_factory=list)
    plugin_trace: list[PluginTraceItem] = field(default_factory=list)
    blocked_code: str = ""
    blocked_message: str = ""

    def __post_init__(self) -> None:
        if not self.original_messages:
            self.original_messages = copy.deepcopy(self.messages)

    def add_tag(self, tag: str) -> None:
        if tag and tag not in self.tags:
            self.tags.append(tag)

    def add_trace(
        self,
        plugin: str,
        priority: int,
        phase: str,
        status: str,
        detail: str,
        duration_ms: float,
    ) -> None:
        self.plugin_trace.append(
            PluginTraceItem(
                plugin=plugin,
                priority=priority,
                phase=phase,
                status=status,
                detail=detail,
                duration_ms=duration_ms,
            )
        )


class BasePlugin(ABC):
    name: str = ""
    title: str = ""
    file_path: str = ""
    description: str = ""
    default_priority: int = 50
    phase: str = "pre"
    default_fail_mode: str = "open"
    default_enabled: bool = True
    hooks: list[str] = []
    default_config: dict[str, Any] = {}
    config_schema: list[dict[str, Any]] = []
    default_error_code: str = "plugin_blocked"
    default_error_message: str = "请求被网关策略拦截，请稍后重试"

    async def before_request(self, ctx: PluginContext, config: dict[str, Any]) -> str | None:
        return None

    def on_stream_chunk(self, ctx: PluginContext, chunk_text: str, config: dict[str, Any]) -> str:
        return chunk_text

    def on_stream_flush(self, ctx: PluginContext, config: dict[str, Any], channel: str = "content") -> str:
        return ""

    async def after_response(self, ctx: PluginContext, config: dict[str, Any]) -> str | None:
        return None

    async def on_error(self, ctx: PluginContext, error: Exception, config: dict[str, Any]) -> str | None:
        return None


@dataclass
class ResolvedPlugin:
    plugin: BasePlugin
    priority: int
    fail_mode: str
    enabled: bool
    config: dict[str, Any]
    overridden: bool = False


class PluginManager:
    def __init__(self) -> None:
        self._plugins: dict[str, BasePlugin] = {}
        self._external_names: set[str] = set()
        self._global_configs: dict[str, dict[str, Any]] = {}
        self._overrides: dict[str, dict[str, bool]] = {}

    def register(self, plugin: BasePlugin, *, external: bool = False) -> None:
        self._plugins[plugin.name] = plugin
        if external:
            self._external_names.add(plugin.name)
        else:
            self._external_names.discard(plugin.name)
        if plugin.name not in self._global_configs:
            self._global_configs[plugin.name] = {
                "enabled": plugin.default_enabled,
                "priority": plugin.default_priority,
                "fail_mode": plugin.default_fail_mode,
                "config": copy.deepcopy(plugin.default_config),
            }

    def unregister_external(self) -> None:
        for name in list(self._external_names):
            self._plugins.pop(name, None)
        self._external_names.clear()

    def is_external(self, plugin_name: str) -> bool:
        return plugin_name in self._external_names

    def all_plugins(self) -> list[BasePlugin]:
        return list(self._plugins.values())

    async def sync_from_db(self, db: AsyncSession) -> None:
        result = await db.execute(select(PluginConfig))
        db_rows = {row.name: row for row in result.scalars().all()}

        dirty = False
        for plugin in self._plugins.values():
            row = db_rows.get(plugin.name)
            if row is None:
                row = PluginConfig(
                    name=plugin.name,
                    enabled=plugin.default_enabled,
                    priority=plugin.default_priority,
                    fail_mode=plugin.default_fail_mode,
                    config_json=json.dumps(plugin.default_config, ensure_ascii=False),
                )
                db.add(row)
                dirty = True
            self._global_configs[plugin.name] = {
                "enabled": row.enabled,
                "priority": row.priority,
                "fail_mode": row.fail_mode,
                "config": json.loads(row.config_json or "{}"),
            }

        if dirty:
            await db.commit()

        ov_result = await db.execute(select(KeyPluginOverride))
        overrides: dict[str, dict[str, bool]] = {}
        for ov in ov_result.scalars().all():
            overrides.setdefault(ov.key_value, {})[ov.plugin_name] = ov.enabled
        self._overrides = overrides

    def resolve_all(self, key_value: str | None = None) -> list[ResolvedPlugin]:
        resolved: list[ResolvedPlugin] = []
        key_ov = self._overrides.get(key_value or "", {})
        for name, plugin in self._plugins.items():
            cfg = self._global_configs.get(name, {})
            enabled = bool(cfg.get("enabled", plugin.default_enabled))
            overridden = False
            if name in key_ov:
                enabled = key_ov[name]
                overridden = True
            resolved.append(
                ResolvedPlugin(
                    plugin=plugin,
                    priority=int(cfg.get("priority", plugin.default_priority)),
                    fail_mode=str(cfg.get("fail_mode", plugin.default_fail_mode)),
                    enabled=enabled,
                    config=copy.deepcopy(cfg.get("config", plugin.default_config)),
                    overridden=overridden,
                )
            )
        resolved.sort(key=lambda item: (item.priority, item.plugin.name))
        return resolved

    def resolve_active(self, key_value: str | None, phase: str | None = None) -> list[ResolvedPlugin]:
        items = [r for r in self.resolve_all(key_value) if r.enabled]
        if phase is not None:
            items = [r for r in items if r.plugin.phase == phase]
        return items

    async def run_before_request(self, ctx: PluginContext) -> None:
        active = self.resolve_active(ctx.api_key, phase="pre")
        for item in active:
            t0 = time.monotonic()
            try:
                detail = await item.plugin.before_request(ctx, item.config)
                elapsed = (time.monotonic() - t0) * 1000
                status = "warn" if detail and ("脱敏" in detail or "降级" in detail or "熔断" in detail) else "ok"
                if detail:
                    ctx.add_trace(item.plugin.name, item.priority, "pre", status, detail, elapsed)
                if ctx.short_circuit_text is not None:
                    break
            except PluginBlockError as exc:
                elapsed = (time.monotonic() - t0) * 1000
                custom_code = str(item.config.get("custom_error_code") or "").strip()
                custom_msg = str(item.config.get("custom_error_message") or "").strip()
                final_code = custom_code or exc.error_code or item.plugin.default_error_code
                final_msg = custom_msg or exc.message or item.plugin.default_error_message
                ctx.status_code = exc.status_code
                ctx.blocked_code = final_code
                ctx.blocked_message = final_msg
                ctx.add_tag("blocked")
                ctx.add_trace(item.plugin.name, item.priority, "pre", "error", final_msg, elapsed)
                if custom_code or custom_msg:
                    raise PluginBlockError(exc.status_code, final_code, final_msg, exc.plugin_name) from exc
                raise
            except Exception as exc:
                elapsed = (time.monotonic() - t0) * 1000
                if item.fail_mode == "closed":
                    custom_code = str(item.config.get("custom_error_code") or "").strip()
                    custom_msg = str(item.config.get("custom_error_message") or "").strip()
                    final_code = custom_code or item.plugin.default_error_code or "plugin_error"
                    final_msg = custom_msg or item.plugin.default_error_message or f"策略 {item.plugin.title} 执行异常: {exc}"
                    ctx.status_code = 500
                    ctx.blocked_code = final_code
                    ctx.blocked_message = final_msg
                    ctx.add_trace(item.plugin.name, item.priority, "pre", "error", final_msg, elapsed)
                    raise PluginBlockError(500, final_code, final_msg, item.plugin.name) from exc
                ctx.add_trace(
                    item.plugin.name,
                    item.priority,
                    "pre",
                    "warn",
                    f"Fail-Open 自动跳过异常: {exc}",
                    elapsed,
                )

    def run_on_stream_chunk(self, ctx: PluginContext, chunk_text: str, *, channel: str = "content") -> str:
        text = chunk_text
        for item in self.resolve_active(ctx.api_key):
            try:
                fn = getattr(item.plugin, "on_stream_chunk_channel", None)
                if callable(fn):
                    text = fn(ctx, text, item.config, channel=channel)
                else:
                    text = item.plugin.on_stream_chunk(ctx, text, item.config)
            except Exception:
                continue
        return text

    def flush_stream_chunks(self, ctx: PluginContext, *, channel: str = "content") -> str:
        text = ""
        for item in self.resolve_active(ctx.api_key):
            try:
                if text:
                    fn = getattr(item.plugin, "on_stream_chunk_channel", None)
                    if callable(fn):
                        text = fn(ctx, text, item.config, channel=channel)
                    else:
                        text = item.plugin.on_stream_chunk(ctx, text, item.config)
                tail = item.plugin.on_stream_flush(ctx, item.config, channel=channel)
                if tail:
                    text += tail
            except Exception:
                continue
        return text

    async def run_after_response(self, ctx: PluginContext) -> None:
        for item in self.resolve_active(ctx.api_key):
            t0 = time.monotonic()
            try:
                detail = await item.plugin.after_response(ctx, item.config)
                elapsed = (time.monotonic() - t0) * 1000
                if detail:
                    ctx.add_trace(item.plugin.name, item.priority, "post", "ok", detail, elapsed)
            except Exception as exc:
                elapsed = (time.monotonic() - t0) * 1000
                ctx.add_trace(
                    item.plugin.name,
                    item.priority,
                    "post",
                    "warn",
                    f"后置插件 Fail-Open 跳过: {exc}",
                    elapsed,
                )

    async def run_on_error(self, ctx: PluginContext, error: Exception) -> None:
        for item in self.resolve_active(ctx.api_key):
            try:
                await item.plugin.on_error(ctx, error, item.config)
            except Exception:
                continue


plugin_manager = PluginManager()
