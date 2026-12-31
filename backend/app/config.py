from __future__ import annotations

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    omnigate_app_name: str = "OmniGate"
    omnigate_database_url: str = "sqlite+aiosqlite:///./omnigate.db"
    omnigate_cors_origins: str = "http://localhost:5173,http://127.0.0.1:5173"
    omnigate_plugins_dir: str = "plugins_ext"

    # Admin Auth & Secret Encryption
    omnigate_admin_auth_enabled: bool = True
    omnigate_admin_user: str = "admin"
    omnigate_admin_password: str = "omnigate123"
    omnigate_secret_key: str = "omnigate-dev-secret-change-me-in-prod-2026"
    omnigate_jwt_expire_hours: int = 24
    omnigate_allow_private_upstream_urls: bool = False
    omnigate_trusted_proxies: str = "127.0.0.1,::1"
    omnigate_debug: bool = False
    omnigate_timezone_offset_hours: int = 8
    omnigate_metrics_token: str = ""

    # Pluggable Redis Backend (leave empty for local zero-dependency in-memory mode)
    omnigate_redis_url: str = ""

    # Optional SMTP Mail Server (can also be configured live in Admin Console -> Notifications)
    omnigate_smtp_host: str = ""
    omnigate_smtp_port: int = 587
    omnigate_smtp_username: str = ""
    omnigate_smtp_password: str = ""
    omnigate_smtp_from: str = ""
    omnigate_smtp_use_tls: bool = True
    omnigate_smtp_use_ssl: bool = False
    omnigate_smtp_default_to: str = ""
    omnigate_sunset_poll_seconds: int = 60

    # Optional OpenTelemetry OTLP/HTTP JSON Exporter (e.g. http://jaeger:4318/v1/traces)
    omnigate_otlp_endpoint: str = ""
    omnigate_otlp_headers: str = ""
    omnigate_otlp_service_name: str = "omnigate-gateway"

    deepseek_api_key: str = ""
    dashscope_api_key: str = ""
    zhipu_api_key: str = ""

    @property
    def cors_origin_list(self) -> list[str]:
        return [o.strip() for o in self.omnigate_cors_origins.split(",") if o.strip()]


settings = Settings()
