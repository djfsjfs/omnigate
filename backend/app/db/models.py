from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import Boolean, DateTime, Float, ForeignKey, Index, Integer, String, Text, UniqueConstraint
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
    endpoint_overrides_json: Mapped[str] = mapped_column(Text, default="{}")
    timeout_sec: Mapped[int] = mapped_column(Integer, default=30)
    region_tag: Mapped[str] = mapped_column(String(32), default="")  # e.g. cn-mainland | overseas | private-vpc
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
    api_key: Mapped[str] = mapped_column(Text, default="")
    priority: Mapped[int] = mapped_column(Integer, default=1)  # 兜底顺序：数字越小越优先
    weight: Mapped[int] = mapped_column(Integer, default=1)  # 同优先级多 Key 加权负载均衡权重（1~100）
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
    upstream_endpoint_override: Mapped[str] = mapped_column(String(500), default="")
    bound_key_id: Mapped[int | None] = mapped_column(
        ForeignKey("provider_api_keys.id", ondelete="SET NULL"),
        nullable=True,
    )
    fallback_to_backup_keys: Mapped[bool] = mapped_column(Boolean, default=True)
    priority: Mapped[int] = mapped_column(Integer, default=1)
    traffic_weight: Mapped[int] = mapped_column(Integer, default=0)  # 0=纯按优先级路由; >0=参与同模型灰度加权分流
    ttft_timeout_sec: Mapped[int] = mapped_column(Integer, default=0)  # 0=沿用供应商超时; >0=流式首字超时快速切换(秒)

    # Multi-tier pricing (CNY / 1M tokens)
    price_in_per_1m: Mapped[float] = mapped_column(Float, default=2.0)
    price_out_per_1m: Mapped[float] = mapped_column(Float, default=8.0)
    price_cache_hit_per_1m: Mapped[float] = mapped_column(Float, default=0.5)
    price_cache_write_per_1m: Mapped[float] = mapped_column(Float, default=0.0)
    discount_rate: Mapped[float] = mapped_column(Float, default=1.0)  # 1.0=原价, 0.5=5折

    # Pluggable multimodal / custom rule billing (token | per_image | per_10k_chars | per_minute | per_request | tiered_matrix | custom_formula | realtime_ws | plugin)
    billing_mode: Mapped[str] = mapped_column(String(32), default="token")
    billing_config_json: Mapped[str] = mapped_column(Text, default="{}")
    execution_config_json: Mapped[str] = mapped_column(Text, default="{}")

    # Off-peak pricing (e.g. DeepSeek 00:30-08:30 50% off)
    off_peak_enabled: Mapped[bool] = mapped_column(Boolean, default=False)
    off_peak_mode: Mapped[str] = mapped_column(String(16), default="peak")  # peak | off_peak
    off_peak_rules_json: Mapped[str] = mapped_column(Text, default="[]")
    off_peak_start: Mapped[str] = mapped_column(String(8), default="00:30")
    off_peak_end: Mapped[str] = mapped_column(String(8), default="08:30")
    off_peak_discount: Mapped[float] = mapped_column(Float, default=0.5)

    # Free quota management (like Aliyun Bailian) & always-free flag
    is_always_free: Mapped[bool] = mapped_column(Boolean, default=False)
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

    # Model sunset / deprecation schedule & advance notification
    sunset_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True, default=None, index=True)
    sunset_notice_hours: Mapped[int] = mapped_column(Integer, default=24)
    sunset_notify_channels: Mapped[str] = mapped_column(String(24), default="both")  # both | in_app | email
    sunset_replacement_model: Mapped[str] = mapped_column(String(120), default="")
    sunset_note: Mapped[str] = mapped_column(String(512), default="")
    sunset_notified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True, default=None)
    sunset_auto_disable: Mapped[bool] = mapped_column(Boolean, default=False)

    enabled: Mapped[bool] = mapped_column(Boolean, default=True)

    provider: Mapped[Provider] = relationship(back_populates="models")
    bound_key: Mapped[ProviderApiKey | None] = relationship(lazy="selectin")


class VirtualKey(Base):
    """接入网关的应用与 App Key"""

    __tablename__ = "virtual_keys"
    __table_args__ = {"sqlite_autoincrement": True}

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    key_value: Mapped[str] = mapped_column(String(128), unique=True, index=True, nullable=False)
    key_hash: Mapped[str] = mapped_column(String(64), default="", index=True)
    key_masked: Mapped[str] = mapped_column(String(64), default="")
    secondary_key_hash: Mapped[str] = mapped_column(String(64), default="", index=True)
    secondary_key_masked: Mapped[str] = mapped_column(String(64), default="")
    secondary_key_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True, default=None)
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    allowed_models: Mapped[str] = mapped_column(String(255), default="*")
    allowed_regions: Mapped[str] = mapped_column(String(255), default="")  # 逗号分隔合规区域白名单，空=不限
    model_access_mode: Mapped[str] = mapped_column(String(16), default="all")  # all | restricted
    rpm_limit: Mapped[int] = mapped_column(Integer, default=0)
    tpm_limit: Mapped[int] = mapped_column(Integer, default=0)
    budget_cny: Mapped[float] = mapped_column(Float, default=50.0)
    used_cny: Mapped[float] = mapped_column(Float, default=0.0)
    reserved_cny: Mapped[float] = mapped_column(Float, default=0.0)
    soft_budget_pct: Mapped[int] = mapped_column(Integer, default=0)  # 0=关闭; 1~99=触发软上限自动降级百分比
    downgrade_model: Mapped[str] = mapped_column(String(120), default="")  # 触发预算软上限后自动降级的目标逻辑模型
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
    model_name: Mapped[str] = mapped_column(String(120), nullable=False, index=True)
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
    __table_args__ = (
        Index("ix_audit_logs_status_created", "status_code", "created_at"),
        Index("ix_audit_logs_model_created", "logical_model", "created_at"),
        Index("ix_audit_logs_dept_created", "department", "created_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    request_id: Mapped[str] = mapped_column(String(64), index=True, nullable=False)
    key_value: Mapped[str] = mapped_column(String(128), index=True, nullable=False)
    logical_model: Mapped[str] = mapped_column(String(120), index=True, nullable=False)
    provider_name: Mapped[str] = mapped_column(String(100), nullable=False)
    provider_key_label: Mapped[str] = mapped_column(String(80), default="")
    status_code: Mapped[int] = mapped_column(Integer, default=200, index=True)
    tags: Mapped[str] = mapped_column(String(255), default="")
    ttft_ms: Mapped[int] = mapped_column(Integer, default=0)
    total_ms: Mapped[int] = mapped_column(Integer, default=0)
    prompt_tokens: Mapped[int] = mapped_column(Integer, default=0)
    completion_tokens: Mapped[int] = mapped_column(Integer, default=0)
    cached_tokens: Mapped[int] = mapped_column(Integer, default=0)
    cache_write_tokens: Mapped[int] = mapped_column(Integer, default=0)
    free_tokens_consumed: Mapped[int] = mapped_column(Integer, default=0)
    cost_cny: Mapped[float] = mapped_column(Float, default=0.0)
    department: Mapped[str] = mapped_column(String(80), default="", index=True)
    caller_user: Mapped[str] = mapped_column(String(120), default="", index=True)
    caller_trace_id: Mapped[str] = mapped_column(String(120), default="")
    cost_tags: Mapped[str] = mapped_column(String(255), default="")
    prompt_preview: Mapped[str] = mapped_column(String(240), default="")
    request_payload_json: Mapped[str] = mapped_column(Text, default="")
    plugin_trace_json: Mapped[str] = mapped_column(Text, default="[]")
    payload_uri: Mapped[str] = mapped_column(String(512), default="")
    trace_ref: Mapped[str] = mapped_column(String(255), default="")
    async_task_id: Mapped[str] = mapped_column(String(64), default="", index=True)
    task_phase: Mapped[str] = mapped_column(String(24), default="sync")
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
    __table_args__ = {"sqlite_autoincrement": True}

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    username: Mapped[str] = mapped_column(String(64), unique=True, index=True, nullable=False)
    display_name: Mapped[str] = mapped_column(String(80), default="")
    email: Mapped[str] = mapped_column(String(120), default="")
    password_hash: Mapped[str] = mapped_column(String(255), nullable=False)
    totp_secret_enc: Mapped[str] = mapped_column(String(255), default="")
    totp_enabled: Mapped[bool] = mapped_column(Boolean, default=False)
    token_version: Mapped[int] = mapped_column(Integer, default=1)
    role: Mapped[str] = mapped_column(String(48), default="developer", index=True)  # references Role.code
    allowed_app_ids_json: Mapped[str] = mapped_column(Text, default="[]")
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    last_login_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True, default=None)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)


class AdminAuditLog(Base):
    """控制台管理操作审计日志（记录配置变更、角色权限修改与成员管理）"""

    __tablename__ = "admin_audit_logs"
    __table_args__ = (
        Index("ix_admin_audit_res_created", "resource_type", "created_at"),
    )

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


class InAppNotification(Base):
    """站内通知消息（支持广播给所有用户 '*' 或定向通知指定用户）"""

    __tablename__ = "in_app_notifications"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    title: Mapped[str] = mapped_column(String(160), nullable=False)
    content: Mapped[str] = mapped_column(Text, default="")
    level: Mapped[str] = mapped_column(String(16), default="warning")  # info | warning | critical
    category: Mapped[str] = mapped_column(String(32), default="model_sunset", index=True)
    related_model: Mapped[str] = mapped_column(String(120), default="")
    recipient_username: Mapped[str] = mapped_column(String(64), default="*", index=True)  # "*" = 所有用户
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, index=True)


class NotificationRead(Base):
    """站内通知用户级已读回执"""

    __tablename__ = "notification_reads"
    __table_args__ = (UniqueConstraint("notification_id", "username", name="uq_notif_user_read"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    notification_id: Mapped[int] = mapped_column(
        ForeignKey("in_app_notifications.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    username: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    read_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)


class SystemSetting(Base):
    """键值对系统设置（用于持久化 SMTP 邮件服务器、SSO、OTLP、质量抽检等全局配置）"""

    __tablename__ = "system_settings"

    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value_json: Mapped[str] = mapped_column(Text, default="{}")
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, onupdate=utc_now)


class DepartmentBudget(Base):
    """部门/项目级硬预算池与定期 FinOps 报表配置（同部门所有应用共享硬上限）"""

    __tablename__ = "department_budgets"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    department: Mapped[str] = mapped_column(String(80), unique=True, index=True, nullable=False)
    budget_cny: Mapped[float] = mapped_column(Float, default=500.0)
    used_cny: Mapped[float] = mapped_column(Float, default=0.0)
    soft_budget_pct: Mapped[int] = mapped_column(Integer, default=0)
    downgrade_model: Mapped[str] = mapped_column(String(120), default="")
    budget_period: Mapped[str] = mapped_column(String(16), default="monthly")  # daily | monthly | total
    budget_reset_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True, default=None)
    owner_email: Mapped[str] = mapped_column(String(255), default="")
    report_schedule: Mapped[str] = mapped_column(String(16), default="weekly")  # none | weekly | monthly
    last_report_sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True, default=None)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)


class RoutingRule(Base):
    """可视化条件路由与多级有序降级链规则"""

    __tablename__ = "routing_rules"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    description: Mapped[str] = mapped_column(String(255), default="")
    priority: Mapped[int] = mapped_column(Integer, default=10, index=True)  # 越小越先匹配
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    match_model: Mapped[str] = mapped_column(String(120), default="*")  # "*" 或具体逻辑模型名
    match_department: Mapped[str] = mapped_column(String(80), default="")  # 空表示不限
    match_app_id: Mapped[int | None] = mapped_column(Integer, nullable=True, default=None)
    min_chars: Mapped[int] = mapped_column(Integer, default=0)
    require_tools: Mapped[bool] = mapped_column(Boolean, default=False)
    require_media: Mapped[bool] = mapped_column(Boolean, default=False)
    target_models_json: Mapped[str] = mapped_column(Text, default="[]")  # 有序降级链 ["modelA","modelB"]
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)


class ApprovalRequest(Base):
    """开发者自助申请与审批流工单（模型开通 / 预算提额）"""

    __tablename__ = "approval_requests"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    applicant_username: Mapped[str] = mapped_column(String(64), index=True, nullable=False)
    request_type: Mapped[str] = mapped_column(String(32), nullable=False)  # model_grant | budget_increase
    app_id: Mapped[int] = mapped_column(Integer, index=True, nullable=False)
    app_name: Mapped[str] = mapped_column(String(120), default="")
    requested_models_json: Mapped[str] = mapped_column(Text, default="[]")
    requested_budget_cny: Mapped[float | None] = mapped_column(Float, nullable=True, default=None)
    reason: Mapped[str] = mapped_column(String(512), default="")
    status: Mapped[str] = mapped_column(String(16), default="pending", index=True)  # pending | approved | rejected
    reviewer_username: Mapped[str] = mapped_column(String(64), default="")
    review_note: Mapped[str] = mapped_column(String(255), default="")
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True, default=None)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, index=True)


class QualityEvalRecord(Base):
    """线上流量抽样自动质检评分记录（LLM-as-a-Judge）"""

    __tablename__ = "quality_eval_records"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    request_id: Mapped[str] = mapped_column(String(64), index=True, nullable=False)
    logical_model: Mapped[str] = mapped_column(String(120), index=True, nullable=False)
    provider_name: Mapped[str] = mapped_column(String(120), default="")
    judge_model: Mapped[str] = mapped_column(String(120), default="heuristic")
    score: Mapped[float] = mapped_column(Float, default=5.0)  # 1.0 ~ 5.0
    dimensions_json: Mapped[str] = mapped_column(Text, default="{}")
    reason: Mapped[str] = mapped_column(String(512), default="")
    prompt_preview: Mapped[str] = mapped_column(String(240), default="")
    response_preview: Mapped[str] = mapped_column(String(240), default="")
    detail_ref: Mapped[str] = mapped_column(String(255), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, index=True)


class McpServer(Base):
    """MCP (Model Context Protocol) 工具网关上游托管配置"""

    __tablename__ = "mcp_servers"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(64), unique=True, index=True, nullable=False)
    title: Mapped[str] = mapped_column(String(120), default="")
    description: Mapped[str] = mapped_column(String(255), default="")
    transport: Mapped[str] = mapped_column(String(24), default="streamable_http")  # streamable_http | sse
    upstream_url: Mapped[str] = mapped_column(String(512), nullable=False)
    auth_header_enc: Mapped[str] = mapped_column(Text, default="")  # Fernet 密文 Authorization / Header
    allowed_tools_json: Mapped[str] = mapped_column(Text, default='["*"]')  # ["*"] 或工具名白名单
    allowed_app_ids_json: Mapped[str] = mapped_column(Text, default="[]")  # [] 表示全部启用应用可用
    cached_tools_json: Mapped[str] = mapped_column(Text, default="[]")  # 最近一次探测到的 tools/list
    call_count: Mapped[int] = mapped_column(Integer, default=0)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)


class ShadowCompareRecord(Base):
    """影子流量镜像对比记录（主模型 vs 候选新模型的延迟、成本、质量评分对比）"""

    __tablename__ = "shadow_compare_records"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    primary_request_id: Mapped[str] = mapped_column(String(64), index=True, nullable=False)
    primary_model: Mapped[str] = mapped_column(String(120), index=True, nullable=False)
    shadow_model: Mapped[str] = mapped_column(String(120), index=True, nullable=False)
    primary_ms: Mapped[int] = mapped_column(Integer, default=0)
    shadow_ms: Mapped[int] = mapped_column(Integer, default=0)
    primary_cost_cny: Mapped[float] = mapped_column(Float, default=0.0)
    shadow_cost_cny: Mapped[float] = mapped_column(Float, default=0.0)
    primary_tokens: Mapped[int] = mapped_column(Integer, default=0)
    shadow_tokens: Mapped[int] = mapped_column(Integer, default=0)
    primary_score: Mapped[float] = mapped_column(Float, default=5.0)
    shadow_score: Mapped[float] = mapped_column(Float, default=5.0)
    shadow_status: Mapped[int] = mapped_column(Integer, default=200)
    prompt_preview: Mapped[str] = mapped_column(String(240), default="")
    primary_preview: Mapped[str] = mapped_column(String(240), default="")
    shadow_preview: Mapped[str] = mapped_column(String(240), default="")
    detail_ref: Mapped[str] = mapped_column(String(255), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, index=True)


class EndUserQuota(Base):
    """终端用户级日/月预算与 RPM 限额（基于 X-OmniGate-User 请求头）"""

    __tablename__ = "end_user_quotas"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[str] = mapped_column(String(120), unique=True, index=True, nullable=False)
    display_name: Mapped[str] = mapped_column(String(120), default="")
    department: Mapped[str] = mapped_column(String(80), default="")
    daily_budget_cny: Mapped[float] = mapped_column(Float, default=0.0)  # 0=不限
    monthly_budget_cny: Mapped[float] = mapped_column(Float, default=0.0)  # 0=不限
    used_daily_cny: Mapped[float] = mapped_column(Float, default=0.0)
    used_monthly_cny: Mapped[float] = mapped_column(Float, default=0.0)
    rpm_limit: Mapped[int] = mapped_column(Integer, default=0)  # 0=不限
    daily_reset_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True, default=None)
    monthly_reset_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True, default=None)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)


class ProviderInvoiceRecord(Base):
    """上游供应商账单核对与偏差审计记录"""

    __tablename__ = "provider_invoice_records"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    provider_name: Mapped[str] = mapped_column(String(120), index=True, nullable=False)
    period_start: Mapped[str] = mapped_column(String(32), nullable=False)  # YYYY-MM-DD
    period_end: Mapped[str] = mapped_column(String(32), nullable=False)  # YYYY-MM-DD
    official_cost_cny: Mapped[float] = mapped_column(Float, default=0.0)
    gateway_cost_cny: Mapped[float] = mapped_column(Float, default=0.0)
    diff_cny: Mapped[float] = mapped_column(Float, default=0.0)
    diff_pct: Mapped[float] = mapped_column(Float, default=0.0)
    gateway_requests: Mapped[int] = mapped_column(Integer, default=0)
    gateway_tokens: Mapped[int] = mapped_column(Integer, default=0)
    diagnosis: Mapped[str] = mapped_column(String(512), default="")
    note: Mapped[str] = mapped_column(String(255), default="")
    created_by: Mapped[str] = mapped_column(String(64), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, index=True)


class BatchJob(Base):
    """离线批量推理任务队列（兼容 /v1/batches，支持低谷折扣时段自动执行）"""

    __tablename__ = "batch_jobs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    batch_id: Mapped[str] = mapped_column(String(64), unique=True, index=True, nullable=False)
    name: Mapped[str] = mapped_column(String(120), default="")
    app_id: Mapped[int] = mapped_column(Integer, index=True, nullable=False)
    app_name: Mapped[str] = mapped_column(String(120), default="")
    model_name: Mapped[str] = mapped_column(String(120), nullable=False)
    status: Mapped[str] = mapped_column(String(24), default="queued", index=True)  # queued|running|completed|failed|cancelled|paused_peak
    off_peak_only: Mapped[bool] = mapped_column(Boolean, default=False)
    concurrency: Mapped[int] = mapped_column(Integer, default=2)
    total_items: Mapped[int] = mapped_column(Integer, default=0)
    completed_items: Mapped[int] = mapped_column(Integer, default=0)
    failed_items: Mapped[int] = mapped_column(Integer, default=0)
    total_tokens: Mapped[int] = mapped_column(Integer, default=0)
    total_cost_cny: Mapped[float] = mapped_column(Float, default=0.0)
    input_items_json: Mapped[str] = mapped_column(Text, default="[]")
    results_json: Mapped[str] = mapped_column(Text, default="[]")
    input_uri: Mapped[str] = mapped_column(String(512), default="")
    results_uri: Mapped[str] = mapped_column(String(512), default="")
    worker_id: Mapped[str] = mapped_column(String(80), default="")
    heartbeat_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True, default=None)
    error_message: Mapped[str] = mapped_column(String(512), default="")
    created_by: Mapped[str] = mapped_column(String(64), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, index=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True, default=None)


class ConfigSnapshot(Base):
    """核心配置版本快照（支持 Diff 对比与一键回滚，保留最近 20 个版本）"""

    __tablename__ = "config_snapshots"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    version_tag: Mapped[str] = mapped_column(String(32), index=True, nullable=False)
    actor_username: Mapped[str] = mapped_column(String(64), default="system")
    change_summary: Mapped[str] = mapped_column(String(255), default="")
    bundle_json: Mapped[str] = mapped_column(Text, default="{}")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, index=True)


class ExternalPluginSource(Base):
    """外部热插拔插件源码持久化表（用于多节点集群同步 plugins_ext/*.py）"""

    __tablename__ = "external_plugin_sources"

    filename: Mapped[str] = mapped_column(String(120), primary_key=True)
    code: Mapped[str] = mapped_column(Text, default="")
    updated_by: Mapped[str] = mapped_column(String(64), default="admin")
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, onupdate=utc_now)


class GatewayTask(Base):
    """同步/异步多模态任务生命周期与两阶段预扣/终态结算账本"""

    __tablename__ = "gateway_tasks"
    __table_args__ = (
        Index("ix_gateway_tasks_status_next_poll", "status", "next_poll_at"),
        Index("ix_gateway_tasks_app_created", "app_key_id", "created_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    task_id: Mapped[str] = mapped_column(String(64), unique=True, index=True, nullable=False)
    request_id: Mapped[str] = mapped_column(String(64), index=True, nullable=False)
    capability: Mapped[str] = mapped_column(String(32), default="videos", index=True)
    app_key_id: Mapped[int] = mapped_column(
        ForeignKey("virtual_keys.id", ondelete="CASCADE"), index=True, nullable=False
    )
    department: Mapped[str] = mapped_column(String(80), default="")
    caller_user: Mapped[str] = mapped_column(String(120), default="")
    cost_tags: Mapped[str] = mapped_column(String(255), default="")
    logical_model: Mapped[str] = mapped_column(String(120), index=True, nullable=False)
    provider_id: Mapped[int | None] = mapped_column(
        ForeignKey("providers.id", ondelete="SET NULL"), nullable=True, default=None
    )
    provider_model_id: Mapped[int | None] = mapped_column(
        ForeignKey("provider_models.id", ondelete="SET NULL"), nullable=True, default=None
    )
    provider_key_id: Mapped[int | None] = mapped_column(
        ForeignKey("provider_api_keys.id", ondelete="SET NULL"), nullable=True, default=None
    )
    provider_name: Mapped[str] = mapped_column(String(100), default="")
    provider_key_label: Mapped[str] = mapped_column(String(80), default="")
    protocol_preset: Mapped[str] = mapped_column(String(64), default="")
    upstream_task_id: Mapped[str] = mapped_column(String(200), default="", index=True)
    upstream_poll_method: Mapped[str] = mapped_column(String(12), default="GET")
    upstream_poll_url: Mapped[str] = mapped_column(String(600), default="")
    upstream_poll_headers_json: Mapped[str] = mapped_column(Text, default="{}")
    upstream_poll_body_json: Mapped[str] = mapped_column(Text, default="")
    upstream_cancel_method: Mapped[str] = mapped_column(String(12), default="POST")
    upstream_cancel_url: Mapped[str] = mapped_column(String(600), default="")
    upstream_content_url: Mapped[str] = mapped_column(String(600), default="")
    status: Mapped[str] = mapped_column(String(24), default="queued", index=True)
    upstream_status: Mapped[str] = mapped_column(String(64), default="")
    progress: Mapped[int] = mapped_column(Integer, default=0)
    billing_status: Mapped[str] = mapped_column(String(24), default="unbilled")
    reserved_cny: Mapped[float] = mapped_column(Float, default=0.0)
    final_cost_cny: Mapped[float] = mapped_column(Float, default=0.0)
    billing_breakdown_json: Mapped[str] = mapped_column(Text, default="{}")
    request_snapshot_json: Mapped[str] = mapped_column(Text, default="{}")
    result_payload_json: Mapped[str] = mapped_column(Text, default="{}")
    error_message: Mapped[str] = mapped_column(String(512), default="")
    poll_attempts: Mapped[int] = mapped_column(Integer, default=0)
    last_polled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True, default=None)
    next_poll_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True, default=None, index=True)
    lease_owner: Mapped[str] = mapped_column(String(80), default="")
    lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True, default=None)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True, default=None)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, index=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, onupdate=utc_now)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True, default=None)
