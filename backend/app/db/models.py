from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import Boolean, DateTime, Float, ForeignKey, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


class Base(DeclarativeBase):
    pass


class Provider(Base):
    """上游模型供应商（只管接入地址、适配器、自定义 Header 与多 API Key 列表）"""

    __tablename__ = "providers"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(100), unique=True, nullable=False)
    adapter_type: Mapped[str] = mapped_column(String(48), default="custom_openai")
    base_url: Mapped[str] = mapped_column(String(255), default="")
    extra_headers_json: Mapped[str] = mapped_column(Text, default="{}")
    timeout_sec: Mapped[int] = mapped_column(Integer, default=30)
    description: Mapped[str] = mapped_column(String(255), default="")
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    avg_ttft_ms: Mapped[int] = mapped_column(Integer, default=300)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)

    api_keys: Mapped[list["ProviderApiKey"]] = relationship(
        back_populates="provider",
        cascade="all, delete-orphan",
        lazy="selectin",
        order_by="ProviderApiKey.priority, ProviderApiKey.id",
    )
    models: Mapped[list["ProviderModel"]] = relationship(
        back_populates="provider",
        cascade="all, delete-orphan",
        lazy="selectin",
        order_by="ProviderModel.id",
    )


class ProviderApiKey(Base):
    """供应商 API Key（不做负载均衡，按 priority 顺序作为主 Key 与失败兜底备 Key，独立熔断）"""

    __tablename__ = "provider_api_keys"
    __table_args__ = (UniqueConstraint("provider_id", "label", name="uq_provider_key_label"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    provider_id: Mapped[int] = mapped_column(ForeignKey("providers.id", ondelete="CASCADE"), index=True, nullable=False)
    label: Mapped[str] = mapped_column(String(80), nullable=False)
    api_key: Mapped[str] = mapped_column(String(255), default="")
    priority: Mapped[int] = mapped_column(Integer, default=1)  # 兜底顺序：数字越小越优先
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    last_health_status: Mapped[str] = mapped_column(String(24), default="unknown")  # unknown | ok | error
    last_health_latency_ms: Mapped[int] = mapped_column(Integer, default=0)
    last_checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True, default=None)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)

    provider: Mapped[Provider] = relationship(back_populates="api_keys")


class ProviderModel(Base):
    """独立管理的模型配置：归属供应商 + 提前绑定主 Key + 多维定价/折扣/免费额度 + 能力规格"""

    __tablename__ = "provider_models"
    __table_args__ = (UniqueConstraint("provider_id", "model_name", name="uq_provider_model_name"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    provider_id: Mapped[int] = mapped_column(ForeignKey("providers.id", ondelete="CASCADE"), index=True, nullable=False)
    model_name: Mapped[str] = mapped_column(String(120), index=True, nullable=False)
    upstream_model: Mapped[str] = mapped_column(String(120), nullable=False)
    bound_key_id: Mapped[int | None] = mapped_column(
        ForeignKey("provider_api_keys.id", ondelete="SET NULL"),
        nullable=True,
    )
    fallback_to_backup_keys: Mapped[bool] = mapped_column(Boolean, default=True)
    priority: Mapped[int] = mapped_column(Integer, default=1)
    traffic_weight: Mapped[int] = mapped_column(Integer, default=0)  # 0=纯按优先级路由; >0=参与同模型灰度加权分流

    # Multi-tier pricing (CNY / 1M tokens)
    price_in_per_1m: Mapped[float] = mapped_column(Float, default=2.0)
    price_out_per_1m: Mapped[float] = mapped_column(Float, default=8.0)
    price_cache_hit_per_1m: Mapped[float] = mapped_column(Float, default=0.5)
    price_cache_write_per_1m: Mapped[float] = mapped_column(Float, default=0.0)
    discount_rate: Mapped[float] = mapped_column(Float, default=1.0)  # 1.0=原价, 0.5=5折

    # Off-peak pricing (e.g. DeepSeek 00:30-08:30 50% off)
    off_peak_enabled: Mapped[bool] = mapped_column(Boolean, default=False)
    off_peak_mode: Mapped[str] = mapped_column(String(16), default="peak")  # peak | off_peak
    off_peak_rules_json: Mapped[str] = mapped_column(Text, default="[]")
    off_peak_start: Mapped[str] = mapped_column(String(8), default="00:30")
    off_peak_end: Mapped[str] = mapped_column(String(8), default="08:30")
    off_peak_discount: Mapped[float] = mapped_column(Float, default=0.5)

    # Free quota management (like Aliyun Bailian)
    free_quota_tokens: Mapped[int] = mapped_column(Integer, default=0)
    used_free_tokens: Mapped[int] = mapped_column(Integer, default=0)
    stop_on_free_exhausted: Mapped[bool] = mapped_column(Boolean, default=False)

    # Context & capabilities metadata
    context_length: Mapped[int] = mapped_column(Integer, default=128000)
    max_input_tokens: Mapped[int] = mapped_column(Integer, default=128000)
    max_output_tokens: Mapped[int] = mapped_column(Integer, default=8192)
    input_modalities: Mapped[str] = mapped_column(String(120), default="text")
    output_modalities: Mapped[str] = mapped_column(String(120), default="text")
    capabilities_json: Mapped[str] = mapped_column(Text, default='["function_calling","structured_output"]')

    enabled: Mapped[bool] = mapped_column(Boolean, default=True)

    provider: Mapped[Provider] = relationship(back_populates="models")
    bound_key: Mapped[ProviderApiKey | None] = relationship(lazy="selectin")


class VirtualKey(Base):
    """接入网关的应用与 App Key"""

    __tablename__ = "virtual_keys"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    key_value: Mapped[str] = mapped_column(String(128), unique=True, index=True, nullable=False)
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    allowed_models: Mapped[str] = mapped_column(String(255), default="*")
    model_access_mode: Mapped[str] = mapped_column(String(16), default="all")  # all | restricted
    rpm_limit: Mapped[int] = mapped_column(Integer, default=60)
    tpm_limit: Mapped[int] = mapped_column(Integer, default=100000)
    budget_cny: Mapped[float] = mapped_column(Float, default=50.0)
    used_cny: Mapped[float] = mapped_column(Float, default=0.0)
    budget_period: Mapped[str] = mapped_column(String(16), default="total")  # total | daily | monthly
    budget_reset_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True, default=None)
    department: Mapped[str] = mapped_column(String(80), default="默认部门", index=True)
    owner_email: Mapped[str] = mapped_column(String(120), default="")
    max_concurrency: Mapped[int] = mapped_column(Integer, default=0)  # 0=不限并发
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True, default=None)
    ip_whitelist: Mapped[str] = mapped_column(String(512), default="")  # 逗号分隔 IP 或 CIDR
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    owner_user_id: Mapped[int | None] = mapped_column(Integer, nullable=True, default=None, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)

    model_grants: Mapped[list["AppModelGrant"]] = relationship(
        back_populates="app",
        cascade="all, delete-orphan",
        order_by="AppModelGrant.model_name",
        lazy="selectin",
    )


class AppModelGrant(Base):
    """应用 -> 对外逻辑模型授权关系表（含可选单模型 RPM / TPM 限流覆盖）"""

    __tablename__ = "app_model_grants"
    __table_args__ = (UniqueConstraint("app_id", "model_name", name="uq_app_model_grant"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    app_id: Mapped[int] = mapped_column(
        ForeignKey("virtual_keys.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    model_name: Mapped[str] = mapped_column(String(100), nullable=False, index=True)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    rpm_limit_override: Mapped[int | None] = mapped_column(Integer, nullable=True, default=None)
    tpm_limit_override: Mapped[int | None] = mapped_column(Integer, nullable=True, default=None)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)

    app: Mapped[VirtualKey] = relationship(back_populates="model_grants")


class PluginConfig(Base):
    """全局插件配置"""

    __tablename__ = "plugin_configs"

    name: Mapped[str] = mapped_column(String(64), primary_key=True)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    priority: Mapped[int] = mapped_column(Integer, default=50)
    fail_mode: Mapped[str] = mapped_column(String(16), default="open")
    config_json: Mapped[str] = mapped_column(Text, default="{}")
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, onupdate=utc_now)


class KeyPluginOverride(Base):
    """租户（虚拟 Key）级插件开关覆盖"""

    __tablename__ = "key_plugin_overrides"
    __table_args__ = (UniqueConstraint("key_value", "plugin_name", name="uq_key_plugin"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    key_value: Mapped[str] = mapped_column(String(128), index=True, nullable=False)
    plugin_name: Mapped[str] = mapped_column(String(64), nullable=False)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False)


class AuditLog(Base):
    """代理请求审计日志"""

    __tablename__ = "audit_logs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    request_id: Mapped[str] = mapped_column(String(64), index=True, nullable=False)
    key_value: Mapped[str] = mapped_column(String(128), index=True, nullable=False)
    logical_model: Mapped[str] = mapped_column(String(64), index=True, nullable=False)
    provider_name: Mapped[str] = mapped_column(String(100), nullable=False)
    provider_key_label: Mapped[str] = mapped_column(String(80), default="")
    status_code: Mapped[int] = mapped_column(Integer, default=200, index=True)
    tags: Mapped[str] = mapped_column(String(128), default="")
    ttft_ms: Mapped[int] = mapped_column(Integer, default=0)
    total_ms: Mapped[int] = mapped_column(Integer, default=0)
    prompt_tokens: Mapped[int] = mapped_column(Integer, default=0)
    completion_tokens: Mapped[int] = mapped_column(Integer, default=0)
    cost_cny: Mapped[float] = mapped_column(Float, default=0.0)
    department: Mapped[str] = mapped_column(String(80), default="", index=True)
    caller_user: Mapped[str] = mapped_column(String(120), default="")
    caller_trace_id: Mapped[str] = mapped_column(String(120), default="")
    prompt_preview: Mapped[str] = mapped_column(String(240), default="")
    plugin_trace_json: Mapped[str] = mapped_column(Text, default="[]")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, index=True)


class AlertWebhook(Base):
    """实时异常与预算告警 Webhook 通道（飞书 / 钉钉 / 企业微信 / 通用 Webhook）"""

    __tablename__ = "alert_webhooks"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    channel_type: Mapped[str] = mapped_column(String(24), default="feishu")  # feishu | dingtalk | wecom | generic
    webhook_url: Mapped[str] = mapped_column(String(512), nullable=False)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    on_budget_warn: Mapped[bool] = mapped_column(Boolean, default=True)
    on_budget_exhausted: Mapped[bool] = mapped_column(Boolean, default=True)
    on_circuit_open: Mapped[bool] = mapped_column(Boolean, default=True)
    on_security_block: Mapped[bool] = mapped_column(Boolean, default=False)
    cooldown_seconds: Mapped[int] = mapped_column(Integer, default=300)
    last_triggered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True, default=None)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)


class PromptTemplate(Base):
    """集中式 Prompt 模板库（支持版本号与按全局/模型/应用动态注入）"""

    __tablename__ = "prompt_templates"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(100), unique=True, nullable=False)
    description: Mapped[str] = mapped_column(String(255), default="")
    version: Mapped[int] = mapped_column(Integer, default=1)
    content: Mapped[str] = mapped_column(Text, default="")
    target_scope: Mapped[str] = mapped_column(String(120), default="global", index=True)  # global | model:<name> | app:<id>
    inject_mode: Mapped[str] = mapped_column(String(16), default="prepend")  # prepend | append | replace
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, onupdate=utc_now)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)


class Role(Base):
    """自定义与系统预置角色（权限点矩阵 + 数据范围）"""

    __tablename__ = "roles"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    code: Mapped[str] = mapped_column(String(48), unique=True, index=True, nullable=False)
    name: Mapped[str] = mapped_column(String(80), nullable=False)
    description: Mapped[str] = mapped_column(String(255), default="")
    is_system: Mapped[bool] = mapped_column(Boolean, default=False)
    data_scope: Mapped[str] = mapped_column(String(16), default="all")  # all | own
    permissions_json: Mapped[str] = mapped_column(Text, default="[]")
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, onupdate=utc_now)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)


class AdminUser(Base):
    """控制台多角色管理成员（绑定角色 + 可选指定负责应用范围）"""

    __tablename__ = "admin_users"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    username: Mapped[str] = mapped_column(String(64), unique=True, index=True, nullable=False)
    display_name: Mapped[str] = mapped_column(String(80), default="")
    password_hash: Mapped[str] = mapped_column(String(255), nullable=False)
    role: Mapped[str] = mapped_column(String(48), default="developer", index=True)  # references Role.code
    allowed_app_ids_json: Mapped[str] = mapped_column(Text, default="[]")
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    last_login_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True, default=None)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)


class AdminAuditLog(Base):
    """控制台管理操作审计日志（记录配置变更、角色权限修改与成员管理）"""

    __tablename__ = "admin_audit_logs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    actor_username: Mapped[str] = mapped_column(String(64), index=True, nullable=False)
    actor_role: Mapped[str] = mapped_column(String(48), default="")
    action: Mapped[str] = mapped_column(String(64), index=True, nullable=False)
    resource_type: Mapped[str] = mapped_column(String(48), index=True, nullable=False)
    resource_name: Mapped[str] = mapped_column(String(160), default="")
    detail: Mapped[str] = mapped_column(String(512), default="")
    client_ip: Mapped[str] = mapped_column(String(64), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, index=True)


class MenuItem(Base):
    """动态菜单与按钮资源树（目录 directory / 菜单 menu / 按钮 button）"""

    __tablename__ = "menus"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    parent_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True, default=None)
    code: Mapped[str] = mapped_column(String(64), unique=True, index=True, nullable=False)
    name: Mapped[str] = mapped_column(String(80), nullable=False)
    node_type: Mapped[str] = mapped_column(String(16), default="menu")  # directory | menu | button
    route_type: Mapped[str] = mapped_column(String(16), default="builtin")  # builtin | iframe | external
    component_key: Mapped[str] = mapped_column(String(64), default="")  # providers, models, plugins, ...
    external_url: Mapped[str] = mapped_column(String(512), default="")  # for iframe / external
    perm_code: Mapped[str] = mapped_column(String(80), default="", index=True)
    icon: Mapped[str] = mapped_column(String(32), default="")
    sort_order: Mapped[int] = mapped_column(Integer, default=100)
    visible: Mapped[bool] = mapped_column(Boolean, default=True)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    is_system: Mapped[bool] = mapped_column(Boolean, default=False)
    description: Mapped[str] = mapped_column(String(255), default="")
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, onupdate=utc_now)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
