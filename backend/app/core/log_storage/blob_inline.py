from __future__ import annotations

from app.core.log_storage.base import ObjectBlobStore, StorageHealth


class InlineBlobStore(ObjectBlobStore):
    """Default zero-dependency blob store that keeps payloads inline in RDBMS Text columns."""

    backend_name = "inline"
    is_external = False

    async def put_bytes(
        self,
        key: str,
        data: bytes,
        *,
        content_type: str = "application/octet-stream",
    ) -> str:
        return ""

    async def get_bytes(self, uri: str) -> bytes | None:
        return None

    async def delete(self, uri: str) -> bool:
        return True

    async def health_check(self) -> StorageHealth:
        return StorageHealth(
            backend=self.backend_name,
            ok=True,
            detail="使用关系型主库内嵌列（默认零依赖模式，未启用独立对象存储）",
            stats={"mode": "embedded_rdbms"},
        )
