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

    # Pluggable Distributed Cluster Coordination (standalone dev by default, distributed by config)
    omnigate_cluster_mode: str = "auto"  # auto | standalone | distributed
    omnigate_cluster_backend: str = "auto"  # auto | memory | redis | custom
    omnigate_node_id: str = ""
    omnigate_cluster_sync_interval_sec: int = 60
    omnigate_batch_lease_timeout_sec: int = 120

    # Pluggable Multi-Tier Log Storage (Document/Search Store + Object Storage)
    omnigate_doc_store_backend: str = "inline"  # inline | mongodb | elasticsearch | custom
    omnigate_mongo_url: str = ""
    omnigate_mongo_db: str = "omnigate_logs"
    omnigate_es_url: str = ""
    omnigate_es_api_key: str = ""
    omnigate_es_index_prefix: str = "omnigate"
    omnigate_doc_ttl_days: int = 30

    omnigate_object_store_backend: str = "inline"  # inline | local | s3 | custom
    omnigate_object_local_dir: str = "./data/objects"
    omnigate_s3_endpoint: str = ""
    omnigate_s3_bucket: str = "omnigate-logs"
    omnigate_s3_region: str = "us-east-1"
    omnigate_s3_access_key: str = ""
    omnigate_s3_secret_key: str = ""
    omnigate_s3_prefix: str = "omnigate"
    omnigate_s3_addressing_style: str = "auto"  # auto | path | virtual

    omnigate_log_archive_on_cleanup: bool = True
    omnigate_capture_full_response: bool = False
    omnigate_runtime_log_format: str = "text"  # text | json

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

    # Realtime WebSocket (/v1/realtime) 4-Tier Flow Control & Incremental Metering
    omnigate_ws_max_mps: int = 60
    omnigate_ws_max_frame_bytes: int = 262144  # 256 KB per WS frame
    omnigate_ws_idle_timeout_sec: int = 120
    omnigate_ws_max_session_sec: int = 1800
    omnigate_ws_meter_interval_sec: float = 10.0

    deepseek_api_key: str = ""
    dashscope_api_key: str = ""
    zhipu_api_key: str = ""

    @property
    def cors_origin_list(self) -> list[str]:
        return [o.strip() for o in self.omnigate_cors_origins.split(",") if o.strip()]


settings = Settings()
