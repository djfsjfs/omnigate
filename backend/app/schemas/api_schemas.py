from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field


class ChatMessage(BaseModel):
    model_config = ConfigDict(extra="allow")

    role: str
    content: str | list[dict[str, Any]] | None = None
    name: str | None = None
    tool_call_id: str | None = None
    tool_calls: list[dict[str, Any]] | None = None


class ChatCompletionRequest(BaseModel):
    model_config = ConfigDict(extra="allow")

    model: str = "chat-smart"
    messages: list[ChatMessage]
    stream: bool = False
    temperature: float | None = None
    max_tokens: int | None = None
    top_p: float | None = None
    stop: str | list[str] | None = None
    seed: int | None = None
    tools: list[dict[str, Any]] | None = None
    tool_choice: str | dict[str, Any] | None = None
    parallel_tool_calls: bool | None = None
    response_format: dict[str, Any] | None = None
    stream_options: dict[str, Any] | None = None
    reasoning_effort: str | None = None
    enable_thinking: bool | None = None
    thinking: dict[str, Any] | None = None


class PlaygroundChatRequest(BaseModel):
    model_config = ConfigDict(extra="allow")

    api_key: str = ""
    app_id: int | None = None
    model: str = "chat-smart"
    prompt: str = ""
    messages: list[ChatMessage] | None = None
    temperature: float | None = None
    max_tokens: int | None = None
    tools: list[dict[str, Any]] | None = None
    tool_choice: str | dict[str, Any] | None = None
    response_format: dict[str, Any] | None = None
    reasoning_effort: str | None = None
    enable_thinking: bool | None = None
    stream: bool = False
    simulate_429: bool = False


class PluginUpdateRequest(BaseModel):
    enabled: bool | None = None
    priority: int | None = Field(default=None, ge=1, le=999)
    fail_mode: str | None = None
    config: dict[str, Any] | None = None


class PluginOverrideRequest(BaseModel):
    key_value: str = ""
    app_id: int | None = None
    enabled: bool | None = None


class ProviderApiKeyInput(BaseModel):
    label: str
    api_key: str = ""
    priority: int = Field(default=1, ge=1, le=999)
    enabled: bool = True


class ProviderApiKeyUpdateRequest(BaseModel):
    label: str | None = None
    api_key: str | None = None
    priority: int | None = Field(default=None, ge=1, le=999)
    enabled: bool | None = None


class ProviderCreateRequest(BaseModel):
    """新增供应商：只管供应商连接信息与多 API Key（主 Key + 兜底备 Key），模型在「模型管理」单独配置"""

    name: str
    adapter_type: str = "custom_openai"
    base_url: str = ""
    extra_headers: dict[str, str] = Field(default_factory=dict)
    timeout_sec: int = Field(default=30, ge=1, le=300)
    description: str = ""
    enabled: bool = True
    api_keys: list[ProviderApiKeyInput] = Field(default_factory=list)


class ProviderUpdateRequest(BaseModel):
    name: str | None = None
    adapter_type: str | None = None
    base_url: str | None = None
    extra_headers: dict[str, str] | None = None
    timeout_sec: int | None = Field(default=None, ge=1, le=300)
    description: str | None = None
    enabled: bool | None = None


class ScheduleRule(BaseModel):
    days: list[int] = Field(default_factory=lambda: [1, 2, 3, 4, 5])
    start: str = "09:00"
    end: str = "12:00"


class ModelCreateRequest(BaseModel):
    provider_id: int
    model_name: str
    upstream_model: str | None = None
    bound_key_id: int | None = None
    fallback_to_backup_keys: bool = True
    priority: int = Field(default=1, ge=1, le=999)
    traffic_weight: int = Field(default=0, ge=0, le=1000)

    price_in_per_1m: float = Field(default=2.0, ge=0)
    price_out_per_1m: float = Field(default=8.0, ge=0)
    price_cache_hit_per_1m: float = Field(default=0.5, ge=0)
    price_cache_write_per_1m: float = Field(default=0.0, ge=0)
    discount_rate: float = Field(default=1.0, gt=0, le=1.0)

    off_peak_enabled: bool = False
    off_peak_mode: Literal["peak", "off_peak"] = "peak"
    off_peak_rules: list[ScheduleRule] = Field(default_factory=list)
    off_peak_start: str = "00:30"
    off_peak_end: str = "08:30"
    off_peak_discount: float = Field(default=0.5, gt=0, le=1.0)

    free_quota_tokens: int = Field(default=0, ge=0)
    stop_on_free_exhausted: bool = False

    context_length: int = Field(default=128000, ge=1024)
    max_input_tokens: int = Field(default=128000, ge=1024)
    max_output_tokens: int = Field(default=8192, ge=256)
    input_modalities: list[str] = Field(default_factory=lambda: ["text"])
    output_modalities: list[str] = Field(default_factory=lambda: ["text"])
    capabilities: list[str] = Field(default_factory=lambda: ["function_calling", "structured_output"])

    enabled: bool = True


class ModelUpdateRequest(BaseModel):
    provider_id: int | None = None
    model_name: str | None = None
    upstream_model: str | None = None
    bound_key_id: int | None = None
    clear_bound_key: bool = False
    fallback_to_backup_keys: bool | None = None
    priority: int | None = Field(default=None, ge=1, le=999)
    traffic_weight: int | None = Field(default=None, ge=0, le=1000)

    price_in_per_1m: float | None = Field(default=None, ge=0)
    price_out_per_1m: float | None = Field(default=None, ge=0)
    price_cache_hit_per_1m: float | None = Field(default=None, ge=0)
    price_cache_write_per_1m: float | None = Field(default=None, ge=0)
    discount_rate: float | None = Field(default=None, gt=0, le=1.0)

    off_peak_enabled: bool | None = None
    off_peak_mode: Literal["peak", "off_peak"] | None = None
    off_peak_rules: list[ScheduleRule] | None = None
    off_peak_start: str | None = None
    off_peak_end: str | None = None
    off_peak_discount: float | None = Field(default=None, gt=0, le=1.0)

    free_quota_tokens: int | None = Field(default=None, ge=0)
    used_free_tokens: int | None = Field(default=None, ge=0)
    stop_on_free_exhausted: bool | None = None

    context_length: int | None = Field(default=None, ge=1024)
    max_input_tokens: int | None = Field(default=None, ge=1024)
    max_output_tokens: int | None = Field(default=None, ge=256)
    input_modalities: list[str] | None = None
    output_modalities: list[str] | None = None
    capabilities: list[str] | None = None

    enabled: bool | None = None


class ModelGrantInput(BaseModel):
    model_name: str
    enabled: bool = True
    rpm_limit_override: int | None = Field(default=None, ge=0)
    tpm_limit_override: int | None = Field(default=None, ge=0)


class AppGrantsUpdateRequest(BaseModel):
    model_access_mode: Literal["all", "restricted"] = "restricted"
    grants: list[ModelGrantInput] = Field(default_factory=list)


class VirtualKeyCreateRequest(BaseModel):
    name: str
    allowed_models: str = "*"
    model_access_mode: Literal["all", "restricted"] = "all"
    rpm_limit: int = Field(default=0, ge=0)
    tpm_limit: int = Field(default=0, ge=0)
    budget_cny: float = Field(default=20.0, gt=0)
    budget_period: Literal["total", "daily", "monthly"] = "total"
    department: str = "默认部门"
    owner_email: str = ""
    max_concurrency: int = Field(default=0, ge=0, le=5000)
    expires_at: str | None = None
    ip_whitelist: str = ""


class VirtualKeyUpdateRequest(BaseModel):
    name: str | None = None
    allowed_models: str | None = None
    model_access_mode: Literal["all", "restricted"] | None = None
    rpm_limit: int | None = Field(default=None, ge=0)
    tpm_limit: int | None = Field(default=None, ge=0)
    budget_cny: float | None = Field(default=None, gt=0)
    budget_period: Literal["total", "daily", "monthly"] | None = None
    department: str | None = None
    owner_email: str | None = None
    max_concurrency: int | None = Field(default=None, ge=0, le=5000)
    expires_at: str | None = None
    clear_expires_at: bool = False
    ip_whitelist: str | None = None
    active: bool | None = None


class BatchModelItem(BaseModel):
    model_name: str
    upstream_model: str | None = None
    context_length: int = Field(default=128000, ge=1024)
    max_output_tokens: int = Field(default=8192, ge=256)
    price_in_per_1m: float = Field(default=2.0, ge=0)
    price_out_per_1m: float = Field(default=8.0, ge=0)
    price_cache_hit_per_1m: float = Field(default=0.5, ge=0)


class BatchModelImportRequest(BaseModel):
    provider_id: int
    bound_key_id: int | None = None
    fallback_to_backup_keys: bool = True
    models: list[BatchModelItem] = Field(default_factory=list)


class PluginDryRunRequest(BaseModel):
    model: str = "chat-smart"
    app_id: int | None = None
    prompt: str = ""
    messages: list[ChatMessage] | None = None


class LogCleanupRequest(BaseModel):
    retention_days: int = Field(default=30, ge=0, le=3650)
    include_admin_audit: bool = False
    optimize_db: bool = True
