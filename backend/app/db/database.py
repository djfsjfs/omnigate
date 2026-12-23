from __future__ import annotations

from collections.abc import AsyncGenerator

from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.config import settings
from app.db.models import Base

_connect_args = {"timeout": 15} if settings.omnigate_database_url.startswith("sqlite") else {}
engine = create_async_engine(settings.omnigate_database_url, echo=False, future=True, connect_args=_connect_args)

if settings.omnigate_database_url.startswith("sqlite"):
    @event.listens_for(engine.sync_engine, "connect")
    def _configure_sqlite_pragmas(dbapi_conn, _connection_record) -> None:
        cursor = dbapi_conn.cursor()
        try:
            cursor.execute("PRAGMA journal_mode=WAL")
            cursor.execute("PRAGMA synchronous=NORMAL")
            cursor.execute("PRAGMA busy_timeout=5000")
            cursor.execute("PRAGMA foreign_keys=ON")
        finally:
            cursor.close()

AsyncSessionLocal = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)


async def init_db() -> None:
    async with engine.begin() as conn:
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

            au_cols_res = await conn.execute(text("PRAGMA table_info(admin_users)"))
            au_cols = {row[1] for row in au_cols_res.fetchall()}
            if au_cols:
                if "display_name" not in au_cols:
                    await conn.execute(text("ALTER TABLE admin_users ADD COLUMN display_name VARCHAR(80) DEFAULT ''"))
                if "allowed_app_ids_json" not in au_cols:
                    await conn.execute(text("ALTER TABLE admin_users ADD COLUMN allowed_app_ids_json TEXT DEFAULT '[]'"))
                if "last_login_at" not in au_cols:
                    await conn.execute(text("ALTER TABLE admin_users ADD COLUMN last_login_at DATETIME"))

            await conn.execute(
                text("CREATE INDEX IF NOT EXISTS ix_audit_logs_status_created ON audit_logs (status_code, created_at)")
            )
            await conn.execute(
                text("CREATE INDEX IF NOT EXISTS ix_audit_logs_model_created ON audit_logs (logical_model, created_at)")
            )
            # Promote untouched default 'dir_observability' to top of sidebar (sort_order=5)
            await conn.execute(
                text(
                    "UPDATE menus SET sort_order = 5, name = '观测与总览' "
                    "WHERE code = 'dir_observability' AND sort_order = 40 AND is_system = 1"
                )
            )


async def get_db() -> AsyncGenerator[AsyncSession, None]:
    async with AsyncSessionLocal() as session:
        yield session
