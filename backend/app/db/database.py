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
            await conn.execute(
                text("CREATE INDEX IF NOT EXISTS ix_audit_logs_status_created ON audit_logs (status_code, created_at)")
            )
            await conn.execute(
                text("CREATE INDEX IF NOT EXISTS ix_audit_logs_model_created ON audit_logs (logical_model, created_at)")
            )


async def get_db() -> AsyncGenerator[AsyncSession, None]:
    async with AsyncSessionLocal() as session:
        yield session
