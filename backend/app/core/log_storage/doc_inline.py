from __future__ import annotations

from datetime import datetime
from typing import Any

from app.core.log_storage.base import DocumentLogStore, StorageHealth


class InlineDocumentStore(DocumentLogStore):
    """Default zero-dependency document store that keeps JSON details inline in the RDBMS columns."""

    backend_name = "inline"
    is_external = False

    async def put_audit_trace(self, request_id: str, doc: dict[str, Any]) -> str:
        return ""

    async def get_audit_trace(self, request_id: str) -> dict[str, Any] | None:
        return None

    async def batch_get_audit_traces(self, request_ids: list[str]) -> dict[str, dict[str, Any]]:
        return {}

    async def put_detail_doc(self, collection: str, ref_id: str, doc: dict[str, Any]) -> str:
        return ""

    async def get_detail_doc(self, collection: str, ref_id: str) -> dict[str, Any] | None:
        return None

    async def batch_get_detail_docs(self, collection: str, ref_ids: list[str]) -> dict[str, dict[str, Any]]:
        return {}

    async def delete_before(self, cutoff: datetime | None) -> dict[str, int]:
        return {}

    async def health_check(self) -> StorageHealth:
        return StorageHealth(
            backend=self.backend_name,
            ok=True,
            detail="使用关系型主库内嵌 JSON 列（默认零依赖模式）",
            stats={"mode": "embedded_rdbms"},
        )
