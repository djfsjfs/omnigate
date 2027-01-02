from __future__ import annotations

from collections.abc import AsyncGenerator

from sqlalchemy import event, inspect as sa_inspect, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.config import settings
from app.db.models import Base

_is_sqlite = settings.omnigate_database_url.startswith("sqlite")
_connect_args = {"timeout": 15} if _is_sqlite else {}
_engine_kwargs: dict[str, object] = (
    {"connect_args": _connect_args}
    if _is_sqlite
    else {"pool_pre_ping": True, "pool_size": 10, "max_overflow": 20}
)
engine = create_async_engine(settings.omnigate_database_url, echo=False, future=True, **_engine_kwargs)

if _is_sqlite:
    @event.listens_for(engine.sync_engine, "connect")
    def _configure_sqlite_pragmas(dbapi_conn, _connection_record) -> None:
        cursor = dbapi_conn.cursor()
        try:
            cursor.execute("PRAGMA synchronous=NORMAL")
            cursor.execute("PRAGMA busy_timeout=15000")
            cursor.execute("PRAGMA foreign_keys=ON")
        finally:
            cursor.close()

AsyncSessionLocal = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)


async def init_db() -> None:
    async with engine.begin() as conn:
        if settings.omnigate_database_url.startswith("sqlite"):
            await conn.execute(text("PRAGMA journal_mode=WAL"))
        await conn.run_sync(Base.metadata.create_all)
        # Safe lightweight SQLite column & index migrations so existing local DB data is preserved
        if settings.omnigate_database_url.startswith("sqlite"):
            cols_res = await conn.execute(text("PRAGMA table_info(virtual_keys)"))
            col_names = {row[1] for row in cols_res.fetchall()}
            if "model_access_mode" not in col_names:
                await conn.execute(
                    text("ALTER TABLE virtual_keys ADD COLUMN model_access_mode VARCHAR(16) DEFAULT 'all'")
                )
            if "owner_user_id" not in col_names:
                await conn.execute(
                    text("ALTER TABLE virtual_keys ADD COLUMN owner_user_id INTEGER")
                )
            if "budget_period" not in col_names:
                await conn.execute(
                    text("ALTER TABLE virtual_keys ADD COLUMN budget_period VARCHAR(16) DEFAULT 'total'")
                )
            if "budget_reset_at" not in col_names:
                await conn.execute(
                    text("ALTER TABLE virtual_keys ADD COLUMN budget_reset_at DATETIME")
                )
            if "department" not in col_names:
                await conn.execute(
                    text("ALTER TABLE virtual_keys ADD COLUMN department VARCHAR(80) DEFAULT '默认部门'")
                )
            if "owner_email" not in col_names:
                await conn.execute(
                    text("ALTER TABLE virtual_keys ADD COLUMN owner_email VARCHAR(120) DEFAULT ''")
                )
            if "max_concurrency" not in col_names:
                await conn.execute(
                    text("ALTER TABLE virtual_keys ADD COLUMN max_concurrency INTEGER DEFAULT 0")
                )
            if "expires_at" not in col_names:
                await conn.execute(
                    text("ALTER TABLE virtual_keys ADD COLUMN expires_at DATETIME")
                )
            if "ip_whitelist" not in col_names:
                await conn.execute(
                    text("ALTER TABLE virtual_keys ADD COLUMN ip_whitelist VARCHAR(512) DEFAULT ''")
                )
            if "key_hash" not in col_names:
                await conn.execute(
                    text("ALTER TABLE virtual_keys ADD COLUMN key_hash VARCHAR(64) DEFAULT ''")
                )
            if "key_masked" not in col_names:
                await conn.execute(
                    text("ALTER TABLE virtual_keys ADD COLUMN key_masked VARCHAR(64) DEFAULT ''")
                )
            if "secondary_key_hash" not in col_names:
                await conn.execute(
                    text("ALTER TABLE virtual_keys ADD COLUMN secondary_key_hash VARCHAR(64) DEFAULT ''")
                )
            if "secondary_key_masked" not in col_names:
                await conn.execute(
                    text("ALTER TABLE virtual_keys ADD COLUMN secondary_key_masked VARCHAR(64) DEFAULT ''")
                )
            if "secondary_key_expires_at" not in col_names:
                await conn.execute(
                    text("ALTER TABLE virtual_keys ADD COLUMN secondary_key_expires_at DATETIME")
                )
            if "allowed_regions" not in col_names:
                await conn.execute(
                    text("ALTER TABLE virtual_keys ADD COLUMN allowed_regions VARCHAR(255) DEFAULT ''")
                )
            if "soft_budget_pct" not in col_names:
                await conn.execute(
                    text("ALTER TABLE virtual_keys ADD COLUMN soft_budget_pct INTEGER DEFAULT 0")
                )
            if "downgrade_model" not in col_names:
                await conn.execute(
                    text("ALTER TABLE virtual_keys ADD COLUMN downgrade_model VARCHAR(120) DEFAULT ''")
                )
            if "reserved_cny" not in col_names:
                await conn.execute(
                    text("ALTER TABLE virtual_keys ADD COLUMN reserved_cny REAL DEFAULT 0.0")
                )
            await conn.execute(
                text("CREATE INDEX IF NOT EXISTS ix_virtual_keys_key_hash ON virtual_keys (key_hash)")
            )
            await conn.execute(
                text(
                    "CREATE INDEX IF NOT EXISTS ix_virtual_keys_secondary_key_hash "
                    "ON virtual_keys (secondary_key_hash)"
                )
            )

            prov_cols = {row[1] for row in (await conn.execute(text("PRAGMA table_info(providers)"))).fetchall()}
            if prov_cols and "region_tag" not in prov_cols:
                await conn.execute(
                    text("ALTER TABLE providers ADD COLUMN region_tag VARCHAR(32) DEFAULT ''")
                )
            if prov_cols and "endpoint_overrides_json" not in prov_cols:
                await conn.execute(
                    text("ALTER TABLE providers ADD COLUMN endpoint_overrides_json TEXT DEFAULT '{}'")
                )

            pm_cols = {row[1] for row in (await conn.execute(text("PRAGMA table_info(provider_models)"))).fetchall()}
            if pm_cols and "traffic_weight" not in pm_cols:
                await conn.execute(
                    text("ALTER TABLE provider_models ADD COLUMN traffic_weight INTEGER DEFAULT 0")
                )
            if pm_cols and "ttft_timeout_sec" not in pm_cols:
                await conn.execute(
                    text("ALTER TABLE provider_models ADD COLUMN ttft_timeout_sec INTEGER DEFAULT 0")
                )
            if pm_cols and "is_always_free" not in pm_cols:
                await conn.execute(
                    text("ALTER TABLE provider_models ADD COLUMN is_always_free BOOLEAN DEFAULT 0")
                )
            if pm_cols:
                if "sunset_at" not in pm_cols:
                    await conn.execute(text("ALTER TABLE provider_models ADD COLUMN sunset_at DATETIME"))
                if "sunset_notice_hours" not in pm_cols:
                    await conn.execute(
                        text("ALTER TABLE provider_models ADD COLUMN sunset_notice_hours INTEGER DEFAULT 24")
                    )
                if "sunset_notify_channels" not in pm_cols:
                    await conn.execute(
                        text("ALTER TABLE provider_models ADD COLUMN sunset_notify_channels VARCHAR(24) DEFAULT 'both'")
                    )
                if "sunset_replacement_model" not in pm_cols:
                    await conn.execute(
                        text("ALTER TABLE provider_models ADD COLUMN sunset_replacement_model VARCHAR(120) DEFAULT ''")
                    )
                if "sunset_note" not in pm_cols:
                    await conn.execute(
                        text("ALTER TABLE provider_models ADD COLUMN sunset_note VARCHAR(512) DEFAULT ''")
                    )
                if "sunset_notified_at" not in pm_cols:
                    await conn.execute(text("ALTER TABLE provider_models ADD COLUMN sunset_notified_at DATETIME"))
                if "sunset_auto_disable" not in pm_cols:
                    await conn.execute(
                        text("ALTER TABLE provider_models ADD COLUMN sunset_auto_disable BOOLEAN DEFAULT 0")
                    )
                if "billing_mode" not in pm_cols:
                    await conn.execute(
                        text("ALTER TABLE provider_models ADD COLUMN billing_mode VARCHAR(32) DEFAULT 'token'")
                    )
                if "billing_config_json" not in pm_cols:
                    await conn.execute(
                        text("ALTER TABLE provider_models ADD COLUMN billing_config_json TEXT DEFAULT '{}'")
                    )
                if "upstream_endpoint_override" not in pm_cols:
                    await conn.execute(
                        text("ALTER TABLE provider_models ADD COLUMN upstream_endpoint_override VARCHAR(500) DEFAULT ''")
                    )
                if "execution_config_json" not in pm_cols:
                    await conn.execute(
                        text("ALTER TABLE provider_models ADD COLUMN execution_config_json TEXT DEFAULT '{}'")
                    )

            pk_cols = {row[1] for row in (await conn.execute(text("PRAGMA table_info(provider_api_keys)"))).fetchall()}
            if pk_cols:
                if "weight" not in pk_cols:
                    await conn.execute(
                        text("ALTER TABLE provider_api_keys ADD COLUMN weight INTEGER DEFAULT 1")
                    )
                if "last_health_status" not in pk_cols:
                    await conn.execute(
                        text("ALTER TABLE provider_api_keys ADD COLUMN last_health_status VARCHAR(24) DEFAULT 'unknown'")
                    )
                if "last_health_latency_ms" not in pk_cols:
                    await conn.execute(
                        text("ALTER TABLE provider_api_keys ADD COLUMN last_health_latency_ms INTEGER DEFAULT 0")
                    )
                if "last_checked_at" not in pk_cols:
                    await conn.execute(
                        text("ALTER TABLE provider_api_keys ADD COLUMN last_checked_at DATETIME")
                    )

            al_cols = {row[1] for row in (await conn.execute(text("PRAGMA table_info(audit_logs)"))).fetchall()}
            if al_cols:
                if "department" not in al_cols:
                    await conn.execute(text("ALTER TABLE audit_logs ADD COLUMN department VARCHAR(80) DEFAULT ''"))
                if "caller_user" not in al_cols:
                    await conn.execute(text("ALTER TABLE audit_logs ADD COLUMN caller_user VARCHAR(120) DEFAULT ''"))
                if "caller_trace_id" not in al_cols:
                    await conn.execute(
                        text("ALTER TABLE audit_logs ADD COLUMN caller_trace_id VARCHAR(120) DEFAULT ''")
                    )
                if "cached_tokens" not in al_cols:
                    await conn.execute(
                        text("ALTER TABLE audit_logs ADD COLUMN cached_tokens INTEGER DEFAULT 0")
                    )
                if "cache_write_tokens" not in al_cols:
                    await conn.execute(
                        text("ALTER TABLE audit_logs ADD COLUMN cache_write_tokens INTEGER DEFAULT 0")
                    )
                if "free_tokens_consumed" not in al_cols:
                    await conn.execute(
                        text("ALTER TABLE audit_logs ADD COLUMN free_tokens_consumed INTEGER DEFAULT 0")
                    )
                if "cost_tags" not in al_cols:
                    await conn.execute(
                        text("ALTER TABLE audit_logs ADD COLUMN cost_tags VARCHAR(255) DEFAULT ''")
                    )
                if "request_payload_json" not in al_cols:
                    await conn.execute(
                        text("ALTER TABLE audit_logs ADD COLUMN request_payload_json TEXT DEFAULT ''")
                    )
                if "payload_uri" not in al_cols:
                    await conn.execute(
                        text("ALTER TABLE audit_logs ADD COLUMN payload_uri VARCHAR(512) DEFAULT ''")
                    )
                if "trace_ref" not in al_cols:
                    await conn.execute(
                        text("ALTER TABLE audit_logs ADD COLUMN trace_ref VARCHAR(255) DEFAULT ''")
                    )
                if "async_task_id" not in al_cols:
                    await conn.execute(
                        text("ALTER TABLE audit_logs ADD COLUMN async_task_id VARCHAR(64) DEFAULT ''")
                    )
                if "task_phase" not in al_cols:
                    await conn.execute(
                        text("ALTER TABLE audit_logs ADD COLUMN task_phase VARCHAR(24) DEFAULT 'sync'")
                    )

            qe_cols = {
                row[1] for row in (await conn.execute(text("PRAGMA table_info(quality_eval_records)"))).fetchall()
            }
            if qe_cols and "detail_ref" not in qe_cols:
                await conn.execute(
                    text("ALTER TABLE quality_eval_records ADD COLUMN detail_ref VARCHAR(255) DEFAULT ''")
                )

            sc_cols = {
                row[1] for row in (await conn.execute(text("PRAGMA table_info(shadow_compare_records)"))).fetchall()
            }
            if sc_cols and "detail_ref" not in sc_cols:
                await conn.execute(
                    text("ALTER TABLE shadow_compare_records ADD COLUMN detail_ref VARCHAR(255) DEFAULT ''")
                )

            bj_cols = {
                row[1] for row in (await conn.execute(text("PRAGMA table_info(batch_jobs)"))).fetchall()
            }
            if bj_cols:
                if "input_uri" not in bj_cols:
                    await conn.execute(
                        text("ALTER TABLE batch_jobs ADD COLUMN input_uri VARCHAR(512) DEFAULT ''")
                    )
                if "results_uri" not in bj_cols:
                    await conn.execute(
                        text("ALTER TABLE batch_jobs ADD COLUMN results_uri VARCHAR(512) DEFAULT ''")
                    )
                if "worker_id" not in bj_cols:
                    await conn.execute(
                        text("ALTER TABLE batch_jobs ADD COLUMN worker_id VARCHAR(80) DEFAULT ''")
                    )
                if "heartbeat_at" not in bj_cols:
                    await conn.execute(
                        text("ALTER TABLE batch_jobs ADD COLUMN heartbeat_at DATETIME")
                    )

            au_cols_res = await conn.execute(text("PRAGMA table_info(admin_users)"))
            au_cols = {row[1] for row in au_cols_res.fetchall()}
            if au_cols:
                if "display_name" not in au_cols:
                    await conn.execute(text("ALTER TABLE admin_users ADD COLUMN display_name VARCHAR(80) DEFAULT ''"))
                if "allowed_app_ids_json" not in au_cols:
                    await conn.execute(text("ALTER TABLE admin_users ADD COLUMN allowed_app_ids_json TEXT DEFAULT '[]'"))
                if "last_login_at" not in au_cols:
                    await conn.execute(text("ALTER TABLE admin_users ADD COLUMN last_login_at DATETIME"))
                if "email" not in au_cols:
                    await conn.execute(text("ALTER TABLE admin_users ADD COLUMN email VARCHAR(120) DEFAULT ''"))
                if "totp_secret_enc" not in au_cols:
                    await conn.execute(text("ALTER TABLE admin_users ADD COLUMN totp_secret_enc VARCHAR(255) DEFAULT ''"))
                if "totp_enabled" not in au_cols:
                    await conn.execute(text("ALTER TABLE admin_users ADD COLUMN totp_enabled BOOLEAN DEFAULT 0"))
                if "token_version" not in au_cols:
                    await conn.execute(text("ALTER TABLE admin_users ADD COLUMN token_version INTEGER DEFAULT 1"))

            dbud_cols = {
                row[1] for row in (await conn.execute(text("PRAGMA table_info(department_budgets)"))).fetchall()
            }
            if dbud_cols:
                if "soft_budget_pct" not in dbud_cols:
                    await conn.execute(
                        text("ALTER TABLE department_budgets ADD COLUMN soft_budget_pct INTEGER DEFAULT 0")
                    )
                if "downgrade_model" not in dbud_cols:
                    await conn.execute(
                        text("ALTER TABLE department_budgets ADD COLUMN downgrade_model VARCHAR(120) DEFAULT ''")
                    )

            await conn.execute(
                text("CREATE INDEX IF NOT EXISTS ix_audit_logs_status_created ON audit_logs (status_code, created_at)")
            )
            await conn.execute(
                text("CREATE INDEX IF NOT EXISTS ix_audit_logs_model_created ON audit_logs (logical_model, created_at)")
            )
            await conn.execute(
                text("CREATE INDEX IF NOT EXISTS ix_audit_logs_dept_created ON audit_logs (department, created_at)")
            )
            await conn.execute(
                text("CREATE INDEX IF NOT EXISTS ix_audit_logs_async_task_id ON audit_logs (async_task_id)")
            )
            await conn.execute(
                text(
                    "CREATE INDEX IF NOT EXISTS ix_admin_audit_res_created "
                    "ON admin_audit_logs (resource_type, created_at)"
                )
            )
            # Promote untouched default 'dir_observability' to top of sidebar (sort_order=5)
            await conn.execute(
                text(
                    "UPDATE menus SET sort_order = 5, name = '观测与总览' "
                    "WHERE code = 'dir_observability' AND sort_order = 40 AND is_system = 1"
                )
            )
        else:
            # Dialect-agnostic incremental column sync for PostgreSQL / MySQL upgrades
            def _migrate_non_sqlite(sync_conn) -> None:
                insp = sa_inspect(sync_conn)
                dialect = sync_conn.dialect.name.lower()
                dt_type = "TIMESTAMP WITH TIME ZONE" if "postgres" in dialect else "DATETIME"
                table_additions: dict[str, list[tuple[str, str]]] = {
                    "providers": [
                        ("endpoint_overrides_json", "TEXT DEFAULT '{}'"),
                    ],
                    "provider_models": [
                        ("billing_mode", "VARCHAR(32) DEFAULT 'token'"),
                        ("billing_config_json", "TEXT DEFAULT '{}'"),
                        ("upstream_endpoint_override", "VARCHAR(500) DEFAULT ''"),
                        ("execution_config_json", "TEXT DEFAULT '{}'"),
                    ],
                    "virtual_keys": [
                        ("reserved_cny", "FLOAT DEFAULT 0.0"),
                    ],
                    "audit_logs": [
                        ("payload_uri", "VARCHAR(512) DEFAULT ''"),
                        ("trace_ref", "VARCHAR(255) DEFAULT ''"),
                        ("async_task_id", "VARCHAR(64) DEFAULT ''"),
                        ("task_phase", "VARCHAR(24) DEFAULT 'sync'"),
                    ],
                    "quality_eval_records": [
                        ("detail_ref", "VARCHAR(255) DEFAULT ''"),
                    ],
                    "shadow_compare_records": [
                        ("detail_ref", "VARCHAR(255) DEFAULT ''"),
                    ],
                    "batch_jobs": [
                        ("input_uri", "VARCHAR(512) DEFAULT ''"),
                        ("results_uri", "VARCHAR(512) DEFAULT ''"),
                        ("worker_id", "VARCHAR(80) DEFAULT ''"),
                        ("heartbeat_at", dt_type),
                    ],
                }
                existing_tables = set(insp.get_table_names())
                for tbl, cols in table_additions.items():
                    if tbl not in existing_tables:
                        continue
                    existing_cols = {c["name"] for c in insp.get_columns(tbl)}
                    for col_name, col_ddl in cols:
                        if col_name not in existing_cols:
                            sync_conn.execute(text(f"ALTER TABLE {tbl} ADD COLUMN {col_name} {col_ddl}"))
                if "audit_logs" in existing_tables:
                    existing_indexes = {idx.get("name") for idx in insp.get_indexes("audit_logs")}
                    if "ix_audit_logs_async_task_id" not in existing_indexes:
                        sync_conn.execute(
                            text("CREATE INDEX ix_audit_logs_async_task_id ON audit_logs (async_task_id)")
                        )

            await conn.run_sync(_migrate_non_sqlite)


async def get_db() -> AsyncGenerator[AsyncSession, None]:
    async with AsyncSessionLocal() as session:
        yield session
