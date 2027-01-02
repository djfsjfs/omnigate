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


@dataclass(frozen=True)
class PipelineStageSpec:
    """Immutable microkernel pipeline stage contract (order locked across stages)."""

    id: str
    order: int
    phase: str  # pre | post
    title: str
    short_title: str
    description: str
    priority_min: int
    priority_max: int
    color: str = "indigo"

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "order": self.order,
            "phase": self.phase,
            "title": self.title,
            "short_title": self.short_title,
            "description": self.description,
            "priority_min": self.priority_min,
            "priority_max": self.priority_max,
            "color": self.color,
        }


PIPELINE_STAGES: tuple[PipelineStageSpec, ...] = (
    PipelineStageSpec(
        id="auth_quota",
        order=1,
        phase="pre",
        title="1. 鉴权与零信任配额",
        short_title="鉴权与配额",
        description="App Key 验签、IP 白名单、模型授权、并发槽预占、周期/部门/终端用户预算与消费异常熔断。",
        priority_min=1,
        priority_max=14,
        color="indigo",
    ),
    PipelineStageSpec(
        id="rate_guard",
        order=2,
        phase="pre",
        title="2. 限流、安全护栏与脱敏",
        short_title="限流与脱敏",
        description="智能意图改模、Agent 死循环保护、Prompt 模板注入、RPM/TPM 限流、上下文裁剪、注入拦截与 PII 脱敏。",
        priority_min=15,
        priority_max=37,
        color="cyan",
    ),
    PipelineStageSpec(
        id="cache",
        order=3,
        phase="pre",
        title="3. 精确与语义缓存",
        short_title="缓存短路",
        description="强制位于 PII 脱敏之后执行，支持精确命中与 Embedding 语义缓存 ¥0 短路返回。",
        priority_min=38,
        priority_max=47,
        color="amber",
    ),
    PipelineStageSpec(
        id="route_upstream",
        order=4,
        phase="pre",
        title="4. 路由编排与容灾选路",
        short_title="路由与熔断",
        description="条件路由规则、合规地域过滤、灰度加权分流（Canary）、EWMA 延迟选路与主备 Key 熔断队列。",
        priority_min=48,
        priority_max=79,
        color="emerald",
    ),
    PipelineStageSpec(
        id="stream_filter",
        order=5,
        phase="post",
        title="5. 流式输出护栏与还原",
        short_title="输出护栏",
        description="对模型输出执行跨分片敏感词/密钥实时打码阻断，并在洋葱内层完成 PII 占位符还原。",
        priority_min=80,
        priority_max=88,
        color="rose",
    ),
    PipelineStageSpec(
        id="billing_telemetry",
        order=6,
        phase="post",
        title="6. 精准计费、审计与观测",
        short_title="计费与审计",
        description="多维/多模态精准计费落账、三层日志存储、Prometheus/OTel 指标、告警与异步质量抽检。",
        priority_min=89,
        priority_max=99,
        color="violet",
    ),
)

PIPELINE_STAGE_MAP: dict[str, PipelineStageSpec] = {s.id: s for s in PIPELINE_STAGES}


def infer_plugin_stage(plugin: BasePlugin) -> str:
    """Resolve a plugin's canonical microkernel stage id (explicit declaration or priority fallback)."""
    explicit = str(getattr(plugin, "stage", "") or "").strip()
    if explicit in PIPELINE_STAGE_MAP:
        return explicit
    phase = str(getattr(plugin, "phase", "pre") or "pre").strip().lower()
    prio = int(getattr(plugin, "default_priority", 50))
    if phase == "post":
        return "billing_telemetry" if prio >= 89 else "stream_filter"
    if prio <= 14:
        return "auth_quota"
    if prio <= 37:
        return "rate_guard"
    if prio <= 47:
        return "cache"
    return "route_upstream"


def get_stage_spec(stage_id: str) -> PipelineStageSpec:
    return PIPELINE_STAGE_MAP.get(stage_id) or PIPELINE_STAGE_MAP["route_upstream"]


@dataclass
class PluginTraceItem:
    plugin: str
    priority: int
    phase: str
    status: str  # ok | warn | error | skipped
    detail: str
    duration_ms: float
    stage: str = ""

    def to_dict(self) -> dict[str, Any]:
        d: dict[str, Any] = {
            "plugin": self.plugin,
            "priority": self.priority,
            "phase": self.phase,
            "status": self.status,
            "detail": self.detail,
            "duration_ms": round(self.duration_ms, 2),
        }
        if self.stage:
            d["stage"] = self.stage
        return d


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
    cost_tags: str = ""
    db: AsyncSession | None = None

    request_id: str = field(default_factory=lambda: f"req_{uuid.uuid4().hex[:12]}")
    started_at: float = field(default_factory=time.monotonic)
    original_model: str = ""
    original_messages: list[dict[str, Any]] = field(default_factory=list)

    key_record: VirtualKey | None = None
    model_grant: Any = None
    rate_limit_tpm_bucket: str = ""
    rate_limit_tpm_req_id: str = ""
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
    raw_response_reasoning: str = ""
    response_text: str = ""
    response_reasoning: str = ""
    response_tool_calls: list[dict[str, Any]] = field(default_factory=list)
    internal_trusted: bool = False
    finish_reason: str = "stop"
    prompt_tokens: int = 0
    cached_tokens: int = 0
    cache_write_tokens: int = 0
    completion_tokens: int = 0
    cost_cny: float = 0.0
    billing_metrics: dict[str, Any] = field(default_factory=dict)
    raw_request_body: dict[str, Any] = field(default_factory=dict)
    raw_response_body: dict[str, Any] = field(default_factory=dict)
    _cached_active_plugins: list[Any] | None = field(default=None, repr=False)
    _on_error_dispatched: bool = field(default=False, repr=False)
    _after_response_dispatched: bool = field(default=False, repr=False)
    ttft_ms: int = 0
    total_ms: int = 0

    tags: list[str] = field(default_factory=list)
    plugin_trace: list[PluginTraceItem] = field(default_factory=list)
    blocked_code: str = ""
    blocked_message: str = ""

    def __post_init__(self) -> None:
        if not self.original_model:
            self.original_model = self.logical_model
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
        stage: str = "",
    ) -> None:
        self.plugin_trace.append(
            PluginTraceItem(
                plugin=plugin,
                priority=priority,
                phase=phase,
                status=status,
                detail=detail,
                duration_ms=duration_ms,
                stage=stage,
            )
        )


class BasePlugin(ABC):
    name: str = ""
    title: str = ""
    file_path: str = ""
    description: str = ""
    default_priority: int = 50
    phase: str = "pre"
    stage: str = ""  # Optional explicit stage id from PIPELINE_STAGES; inferred if empty
    kernel_invariant: bool = False  # True for microkernel-protected core plugins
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
    stage: str = ""
    stage_order: int = 4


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

    def unregister_external(self, *, preserve_configs: bool = False) -> None:
        for name in list(self._external_names):
            self._plugins.pop(name, None)
            if not preserve_configs:
                self._global_configs.pop(name, None)
        self._external_names.clear()

    def prune_orphaned_configs(self) -> None:
        """Drop in-memory configs for plugins that are no longer registered after hot-reload."""
        for name in list(self._global_configs.keys()):
            if name not in self._plugins:
                self._global_configs.pop(name, None)

    def is_external(self, plugin_name: str) -> bool:
        return plugin_name in self._external_names

    def all_plugins(self) -> list[BasePlugin]:
        return list(self._plugins.values())

    def get_global_config(self, plugin_name: str) -> dict[str, Any]:
        return copy.deepcopy(self._global_configs.get(plugin_name, {}))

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
            try:
                saved_cfg = json.loads(row.config_json or "{}")
                if not isinstance(saved_cfg, dict):
                    saved_cfg = {}
            except json.JSONDecodeError:
                saved_cfg = {}
            merged_cfg = {**copy.deepcopy(plugin.default_config), **saved_cfg}
            self._global_configs[plugin.name] = {
                "enabled": row.enabled,
                "priority": row.priority,
                "fail_mode": row.fail_mode,
                "config": merged_cfg,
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
        raw_k = (key_value or "").strip()
        key_ov = self._overrides.get(raw_k)
        if key_ov is None and raw_k and not raw_k.startswith("sha256:"):
            from app.core.security import hash_app_key

            key_ov = self._overrides.get(f"sha256:{hash_app_key(raw_k)}")
        key_ov = key_ov or {}
        for name, plugin in self._plugins.items():
            cfg = self._global_configs.get(name, {})
            enabled = bool(cfg.get("enabled", plugin.default_enabled))
            overridden = False
            if name in key_ov:
                enabled = key_ov[name]
                overridden = True
            stage_id = infer_plugin_stage(plugin)
            stage_spec = get_stage_spec(stage_id)
            resolved.append(
                ResolvedPlugin(
                    plugin=plugin,
                    priority=int(cfg.get("priority", plugin.default_priority)),
                    fail_mode=str(cfg.get("fail_mode", plugin.default_fail_mode)),
                    enabled=enabled,
                    config=copy.deepcopy(cfg.get("config", plugin.default_config)),
                    overridden=overridden,
                    stage=stage_spec.id,
                    stage_order=stage_spec.order,
                )
            )
        # Microkernel invariant: stage order is strictly locked (1..6); priority only orders within a stage.
        resolved.sort(key=lambda item: (item.stage_order, item.priority, item.plugin.name))
        return resolved

    def list_stages(self) -> list[dict[str, Any]]:
        return [s.to_dict() for s in PIPELINE_STAGES]

    def resolve_active(self, key_value: str | None, phase: str | None = None) -> list[ResolvedPlugin]:
        items = [r for r in self.resolve_all(key_value) if r.enabled]
        if phase is not None:
            items = [r for r in items if r.plugin.phase == phase]
        return items

    async def run_before_request(self, ctx: PluginContext) -> None:
        # B5: Re-resolve active pre-plugins dynamically if a plugin (e.g. auth_quota normalizing
        # a grace-period secondary key) updates ctx.api_key mid-pipeline so KeyPluginOverride applies!
        resolved_key = ctx.api_key
        active = self.resolve_active(resolved_key, phase="pre")
        executed: set[str] = set()
        idx = 0
        while idx < len(active):
            item = active[idx]
            idx += 1
            if item.plugin.name in executed:
                continue
            executed.add(item.plugin.name)
            t0 = time.monotonic()
            try:
                detail = await item.plugin.before_request(ctx, item.config)
                elapsed = (time.monotonic() - t0) * 1000
                status = "warn" if detail and ("脱敏" in detail or "降级" in detail or "熔断" in detail) else "ok"
                if detail:
                    ctx.add_trace(item.plugin.name, item.priority, "pre", status, detail, elapsed, stage=item.stage)
                if ctx.short_circuit_text is not None:
                    break
                if ctx.api_key != resolved_key:
                    resolved_key = ctx.api_key
                    active = [p for p in self.resolve_active(resolved_key, phase="pre") if p.plugin.name not in executed]
                    idx = 0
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
                ctx.add_trace(item.plugin.name, item.priority, "pre", "error", final_msg, elapsed, stage=item.stage)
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
                    ctx.add_trace(item.plugin.name, item.priority, "pre", "error", final_msg, elapsed, stage=item.stage)
                    raise PluginBlockError(500, final_code, final_msg, item.plugin.name) from exc
                ctx.add_trace(
                    item.plugin.name,
                    item.priority,
                    "pre",
                    "warn",
                    f"Fail-Open 自动跳过异常: {exc}",
                    elapsed,
                    stage=item.stage,
                )

    def _resolve_for_ctx(self, ctx: PluginContext) -> list[ResolvedPlugin]:
        cached = getattr(ctx, "_cached_active_plugins", None)
        if cached is not None:
            return cached
        resolved = self.resolve_active(ctx.api_key)
        ctx._cached_active_plugins = resolved
        return resolved

    def run_on_stream_chunk(self, ctx: PluginContext, chunk_text: str, *, channel: str = "content") -> str:
        text = chunk_text
        # Onion order: post-stage guards (e.g. output_guard=85) inspect raw upstream output
        # BEFORE pre-stage restorers (e.g. pii_guard=30) restore caller placeholders.
        for item in reversed(self._resolve_for_ctx(ctx)):
            try:
                fn = getattr(item.plugin, "on_stream_chunk_channel", None)
                if callable(fn):
                    text = fn(ctx, text, item.config, channel=channel)
                else:
                    text = item.plugin.on_stream_chunk(ctx, text, item.config)
            except PluginBlockError:
                raise
            except Exception as exc:
                if item.fail_mode == "closed":
                    custom_code = str(item.config.get("custom_error_code") or "").strip()
                    custom_msg = str(item.config.get("custom_error_message") or "").strip()
                    final_code = custom_code or item.plugin.default_error_code or "plugin_error"
                    final_msg = custom_msg or item.plugin.default_error_message or f"策略 {item.plugin.title} 流式执行异常: {exc}"
                    ctx.status_code = 500
                    ctx.add_tag("blocked")
                    raise PluginBlockError(500, final_code, final_msg, item.plugin.name) from exc
                continue
        return text

    def flush_stream_chunks(self, ctx: PluginContext, *, channel: str = "content") -> str:
        text = ""
        for item in reversed(self._resolve_for_ctx(ctx)):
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
            except PluginBlockError:
                raise
            except Exception as exc:
                if item.fail_mode == "closed":
                    custom_code = str(item.config.get("custom_error_code") or "").strip()
                    custom_msg = str(item.config.get("custom_error_message") or "").strip()
                    final_code = custom_code or item.plugin.default_error_code or "plugin_error"
                    final_msg = custom_msg or item.plugin.default_error_message or f"策略 {item.plugin.title} 流式刷新异常: {exc}"
                    ctx.status_code = 500
                    ctx.add_tag("blocked")
                    raise PluginBlockError(500, final_code, final_msg, item.plugin.name) from exc
                continue
        return text

    @staticmethod
    def _resolve_custom_error(
        item: ResolvedPlugin,
        default_code: str,
        default_msg: str,
    ) -> tuple[str, str]:
        custom_code = str(item.config.get("custom_error_code") or "").strip()
        custom_msg = str(item.config.get("custom_error_message") or "").strip()
        final_code = custom_code or default_code or item.plugin.default_error_code or "plugin_error"
        final_msg = custom_msg or default_msg or item.plugin.default_error_message or f"策略 {item.plugin.title} 执行异常"
        return final_code, final_msg

    async def run_after_response(self, ctx: PluginContext) -> None:
        if ctx._after_response_dispatched:
            return
        ctx._after_response_dispatched = True
        # Ordering guarantees (respecting Stage 6 billing_telemetry relative priorities):
        # 0: Stages 1~5 post hooks (rate_limit/cache/output_guard) — produce tags/cache/reconcile TPM
        # 1: Stage 6 (billing_telemetry) plugins with priority < billing_audit.priority
        # 2: billing_audit — computes ctx.cost_cny & ctx.total_ms and commits DB used_cny + AuditLog
        # 3: Stage 6 (billing_telemetry) plugins with priority >= billing_audit.priority (observe real cost_cny!)
        # 4: cost_anomaly_guard / agent_loop_guard — detect spend bursts / agent loops using real cost_cny
        # 5: auth_quota — releases concurrency slot & inflight budget AFTER all DB commits & post hooks
        active_items = self.resolve_active(ctx.api_key)
        billing_audit_prio = next(
            (i.priority for i in active_items if i.plugin.name == "billing_audit"),
            90,
        )

        def _post_order(item: ResolvedPlugin) -> tuple[int, int, int, str]:
            n = item.plugin.name
            if n == "auth_quota":
                return (5, item.stage_order, -item.priority, n)
            if n in {"cost_anomaly_guard", "agent_loop_guard"}:
                return (4, item.stage_order, -item.priority, n)
            if n == "billing_audit":
                return (2, item.stage_order, item.priority, n)
            if item.stage == "billing_telemetry":
                bucket = 1 if item.priority < billing_audit_prio else 3
                return (bucket, item.stage_order, item.priority, n)
            return (0, item.stage_order, item.priority, n)

        ordered = sorted(active_items, key=_post_order)
        deferred_block: PluginBlockError | None = None
        for item in ordered:
            t0 = time.monotonic()
            try:
                detail = await item.plugin.after_response(ctx, item.config)
                elapsed = (time.monotonic() - t0) * 1000
                if detail:
                    ctx.add_trace(item.plugin.name, item.priority, "post", "ok", detail, elapsed, stage=item.stage)
            except PluginBlockError as exc:
                elapsed = (time.monotonic() - t0) * 1000
                final_code, final_msg = self._resolve_custom_error(item, exc.error_code, exc.message)
                ctx.status_code = exc.status_code
                ctx.blocked_code = final_code
                ctx.blocked_message = final_msg
                ctx.add_tag("blocked")
                ctx.add_trace(item.plugin.name, item.priority, "post", "error", f"{final_code}: {final_msg}", elapsed, stage=item.stage)
                if deferred_block is None:
                    deferred_block = PluginBlockError(exc.status_code, final_code, final_msg, item.plugin.name)
            except Exception as exc:
                elapsed = (time.monotonic() - t0) * 1000
                if ctx.db is not None:
                    try:
                        await ctx.db.rollback()
                    except Exception:
                        pass
                if item.fail_mode == "closed" and item.plugin.name != "auth_quota":
                    final_code, final_msg = self._resolve_custom_error(
                        item, "plugin_internal_error", f"后置插件 {item.plugin.name} 执行异常（Fail-Closed 阻断）"
                    )
                    ctx.status_code = 500
                    ctx.blocked_code = final_code
                    ctx.blocked_message = final_msg
                    ctx.add_tag("blocked")
                    ctx.add_trace(item.plugin.name, item.priority, "post", "error", f"Fail-Closed 阻断: {exc}", elapsed, stage=item.stage)
                    if deferred_block is None:
                        deferred_block = PluginBlockError(500, final_code, final_msg, item.plugin.name)
                else:
                    ctx.add_trace(
                        item.plugin.name,
                        item.priority,
                        "post",
                        "warn",
                        f"后置插件 Fail-Open 跳过: {exc}",
                        elapsed,
                        stage=item.stage,
                    )
        if deferred_block is not None and not ctx.stream:
            raise deferred_block

    async def run_on_error(self, ctx: PluginContext, error: Exception) -> None:
        if ctx._on_error_dispatched:
            return
        ctx._on_error_dispatched = True
        for item in self.resolve_active(ctx.api_key):
            try:
                await item.plugin.on_error(ctx, error, item.config)
            except Exception:
                continue


plugin_manager = PluginManager()
