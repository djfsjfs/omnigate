from __future__ import annotations

from collections.abc import AsyncGenerator

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.config import settings
from app.db.models import Base

engine = create_async_engine(settings.omnigate_database_url, echo=False, future=True)
AsyncSessionLocal = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)


async def init_db() -> None:
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        # Safe lightweight SQLite column migration so existing local DB data is preserved
        if settings.omnigate_database_url.startswith("sqlite"):
            cols_res = await conn.execute(text("PRAGMA table_info(virtual_keys)"))
            col_names = {row[1] for row in cols_res.fetchall()}
            if "model_access_mode" not in col_names:
                await conn.execute(
                    text("ALTER TABLE virtual_keys ADD COLUMN model_access_mode VARCHAR(16) DEFAULT 'all'")
                )


async def get_db() -> AsyncGenerator[AsyncSession, None]:
    async with AsyncSessionLocal() as session:
        yield session
