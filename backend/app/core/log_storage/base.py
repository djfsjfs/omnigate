from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import datetime
import gzip
import json
from typing import Any


@dataclass
class StorageHealth:
    backend: str
    ok: bool
    detail: str = ""
    stats: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "backend": self.backend,
            "ok": self.ok,
            "detail": self.detail,
            "stats": self.stats,
        }


class DocumentLogStore(ABC):
    """Pluggable document/search store for semi-structured log details (plugin traces, evals, shadow diffs)."""

    backend_name: str = "inline"
    is_external: bool = True

    async def initialize(self) -> None:
        return None

    @abstractmethod
    async def put_audit_trace(self, request_id: str, doc: dict[str, Any]) -> str:
        """Persist an audit trace document and return a reference string."""

    @abstractmethod
    async def get_audit_trace(self, request_id: str) -> dict[str, Any] | None:
        """Fetch a single audit trace document by request_id."""

    async def batch_get_audit_traces(self, request_ids: list[str]) -> dict[str, dict[str, Any]]:
        out: dict[str, dict[str, Any]] = {}
        for rid in request_ids:
            doc = await self.get_audit_trace(rid)
            if doc is not None:
                out[rid] = doc
        return out

    async def search_audit_request_ids(
        self,
        *,
        query: str = "",
        plugin_name: str = "",
        limit: int = 200,
    ) -> list[str] | None:
        """Optional full-text / structured search returning matching request_ids. None means unsupported."""
        return None

    @abstractmethod
    async def put_detail_doc(self, collection: str, ref_id: str, doc: dict[str, Any]) -> str:
        """Persist a semi-structured detail doc (e.g. quality_eval, shadow_compare) and return ref."""

    @abstractmethod
    async def get_detail_doc(self, collection: str, ref_id: str) -> dict[str, Any] | None:
        """Fetch a detail document by collection and ref_id."""

    async def batch_get_detail_docs(self, collection: str, ref_ids: list[str]) -> dict[str, dict[str, Any]]:
        out: dict[str, dict[str, Any]] = {}
        for ref in ref_ids:
            doc = await self.get_detail_doc(collection, ref)
            if doc is not None:
                out[ref] = doc
        return out

    @abstractmethod
    async def delete_before(self, cutoff: datetime | None) -> dict[str, int]:
        """Delete documents older than cutoff (or all documents when cutoff is None)."""

    @abstractmethod
    async def health_check(self) -> StorageHealth:
        """Verify connectivity and return lightweight runtime statistics."""

    async def aclose(self) -> None:
        return None


class ObjectBlobStore(ABC):
    """Pluggable object/blob store for large payloads (replay snapshots, full responses, batch files, cold archives)."""

    backend_name: str = "inline"
    is_external: bool = True

    async def initialize(self) -> None:
        return None

    @abstractmethod
    async def put_bytes(
        self,
        key: str,
        data: bytes,
        *,
        content_type: str = "application/octet-stream",
    ) -> str:
        """Store raw bytes under key and return a canonical URI."""

    @abstractmethod
    async def get_bytes(self, uri: str) -> bytes | None:
        """Load raw bytes by canonical URI, returning None if not found."""

    @abstractmethod
    async def delete(self, uri: str) -> bool:
        """Delete an object by URI. Returns True if deleted or already absent."""

    async def put_json_gz(self, key: str, payload: Any) -> str:
        raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        gz = gzip.compress(raw, compresslevel=6)
        final_key = key if key.endswith(".gz") else f"{key}.gz"
        return await self.put_bytes(final_key, gz, content_type="application/gzip")

    async def get_json_gz(self, uri: str) -> Any | None:
        raw = await self.get_bytes(uri)
        if raw is None:
            return None
        if raw[:2] == b"\x1f\x8b":
            raw = gzip.decompress(raw)
        return json.loads(raw.decode("utf-8"))

    @abstractmethod
    async def health_check(self) -> StorageHealth:
        """Verify connectivity and return lightweight runtime statistics."""

    async def aclose(self) -> None:
        return None
