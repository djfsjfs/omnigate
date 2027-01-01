from __future__ import annotations

from datetime import datetime, timezone
import logging
import re
from typing import Any

from app.core.log_storage.base import DocumentLogStore, StorageHealth

logger = logging.getLogger("omnigate.log_storage.mongo")

try:
    from pymongo import AsyncMongoClient  # type: ignore[import-not-found]

    _HAS_PYMONGO_ASYNC = True
except ImportError:
    AsyncMongoClient = None  # type: ignore[assignment]
    _HAS_PYMONGO_ASYNC = False


class MongoDocumentStore(DocumentLogStore):
    """MongoDB async document store (pymongo >= 4.9 AsyncMongoClient) with automatic TTL expiry."""

    backend_name = "mongodb"
    is_external = True

    _AUDIT_COLLECTION = "audit_traces"
    _ALLOWED_COLLECTIONS = {"audit_traces", "quality_eval_details", "shadow_compare_details"}

    def __init__(
        self,
        mongo_url: str,
        db_name: str = "omnigate_logs",
        *,
        ttl_days: int = 30,
        client: Any | None = None,
        database: Any | None = None,
    ) -> None:
        if client is None and database is None and not _HAS_PYMONGO_ASYNC:
            raise RuntimeError("使用 mongodb 文档后端需要安装 pymongo>=4.9（pip install 'pymongo>=4.9'）")
        self._mongo_url = mongo_url
        self._db_name = db_name or "omnigate_logs"
        self._ttl_days = max(0, int(ttl_days))
        self._owns_client = client is None and database is None
        self._client = client if client is not None else (
            AsyncMongoClient(mongo_url, serverSelectionTimeoutMS=3000) if database is None else None
        )
        self._db = database if database is not None else self._client[self._db_name]
        self._initialized = False

    def _col(self, name: str) -> Any:
        safe = name if name in self._ALLOWED_COLLECTIONS else self._AUDIT_COLLECTION
        return self._db[safe]

    async def initialize(self) -> None:
        if self._initialized:
            return
        try:
            for col_name in self._ALLOWED_COLLECTIONS:
                col = self._col(col_name)
                await col.create_index("ref_id", unique=True)
                if self._ttl_days > 0:
                    await col.create_index("created_at", expireAfterSeconds=self._ttl_days * 86400)
                else:
                    await col.create_index("created_at")
            self._initialized = True
        except Exception as exc:
            logger.warning("[OmniGate MongoStore] index initialization skipped: %s", exc)

    @staticmethod
    def _normalize_dt(value: Any) -> datetime:
        if isinstance(value, datetime):
            return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
        if isinstance(value, str) and value:
            try:
                parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
                return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
            except ValueError:
                pass
        return datetime.now(timezone.utc)

    async def put_audit_trace(self, request_id: str, doc: dict[str, Any]) -> str:
        payload = {
            **doc,
            "ref_id": request_id,
            "request_id": request_id,
            "created_at": self._normalize_dt(doc.get("created_at")),
        }
        await self._col(self._AUDIT_COLLECTION).replace_one(
            {"ref_id": request_id},
            payload,
            upsert=True,
        )
        return f"mongodb://{self._db_name}/{self._AUDIT_COLLECTION}/{request_id}"

    async def get_audit_trace(self, request_id: str) -> dict[str, Any] | None:
        doc = await self._col(self._AUDIT_COLLECTION).find_one({"ref_id": request_id})
        if not isinstance(doc, dict):
            return None
        doc.pop("_id", None)
        return doc

    async def batch_get_audit_traces(self, request_ids: list[str]) -> dict[str, dict[str, Any]]:
        if not request_ids:
            return {}
        cursor = self._col(self._AUDIT_COLLECTION).find({"ref_id": {"$in": list(request_ids)}})
        out: dict[str, dict[str, Any]] = {}
        async for doc in cursor:
            if not isinstance(doc, dict):
                continue
            doc.pop("_id", None)
            rid = str(doc.get("request_id") or doc.get("ref_id") or "")
            if rid:
                out[rid] = doc
        return out

    async def search_audit_request_ids(
        self,
        *,
        query: str = "",
        plugin_name: str = "",
        limit: int = 200,
    ) -> list[str] | None:
        clauses: list[dict[str, Any]] = []
        if plugin_name.strip():
            clauses.append({"plugin_trace.plugin": plugin_name.strip()})
        q_clean = query.strip()
        if q_clean:
            escaped = re.escape(q_clean)
            clauses.append(
                {
                    "$or": [
                        {"prompt_preview": {"$regex": escaped, "$options": "i"}},
                        {"blocked_message": {"$regex": escaped, "$options": "i"}},
                        {"plugin_trace.detail": {"$regex": escaped, "$options": "i"}},
                        {"plugin_trace.plugin": {"$regex": escaped, "$options": "i"}},
                    ]
                }
            )
        filt: dict[str, Any] = {"$and": clauses} if clauses else {}
        cursor = (
            self._col(self._AUDIT_COLLECTION)
            .find(filt, {"request_id": 1, "ref_id": 1})
            .sort("created_at", -1)
            .limit(max(1, min(500, limit)))
        )
        rids: list[str] = []
        async for doc in cursor:
            rid = str(doc.get("request_id") or doc.get("ref_id") or "")
            if rid:
                rids.append(rid)
        return rids

    async def put_detail_doc(self, collection: str, ref_id: str, doc: dict[str, Any]) -> str:
        col_name = collection if collection in self._ALLOWED_COLLECTIONS else self._AUDIT_COLLECTION
        payload = {
            **doc,
            "ref_id": ref_id,
            "created_at": self._normalize_dt(doc.get("created_at")),
        }
        await self._col(col_name).replace_one({"ref_id": ref_id}, payload, upsert=True)
        return f"mongodb://{self._db_name}/{col_name}/{ref_id}"

    async def get_detail_doc(self, collection: str, ref_id: str) -> dict[str, Any] | None:
        col_name = collection if collection in self._ALLOWED_COLLECTIONS else self._AUDIT_COLLECTION
        doc = await self._col(col_name).find_one({"ref_id": ref_id})
        if not isinstance(doc, dict):
            return None
        doc.pop("_id", None)
        return doc

    async def batch_get_detail_docs(self, collection: str, ref_ids: list[str]) -> dict[str, dict[str, Any]]:
        if not ref_ids:
            return {}
        col_name = collection if collection in self._ALLOWED_COLLECTIONS else self._AUDIT_COLLECTION
        cursor = self._col(col_name).find({"ref_id": {"$in": list(ref_ids)}})
        out: dict[str, dict[str, Any]] = {}
        async for doc in cursor:
            if not isinstance(doc, dict):
                continue
            doc.pop("_id", None)
            ref = str(doc.get("ref_id") or "")
            if ref:
                out[ref] = doc
        return out

    async def delete_before(self, cutoff: datetime | None) -> dict[str, int]:
        deleted: dict[str, int] = {}
        filt: dict[str, Any] = {} if cutoff is None else {"created_at": {"$lt": self._normalize_dt(cutoff)}}
        for col_name in self._ALLOWED_COLLECTIONS:
            res = await self._col(col_name).delete_many(filt)
            deleted[col_name] = int(getattr(res, "deleted_count", 0) or 0)
        return deleted

    async def health_check(self) -> StorageHealth:
        try:
            await self._db.command("ping")
            counts: dict[str, int] = {}
            for col_name in self._ALLOWED_COLLECTIONS:
                counts[col_name] = int(await self._col(col_name).estimated_document_count())
            return StorageHealth(
                backend=self.backend_name,
                ok=True,
                detail=f"MongoDB ({self._db_name}) 连接正常",
                stats={"database": self._db_name, "ttl_days": self._ttl_days, "documents": counts},
            )
        except Exception as exc:
            return StorageHealth(
                backend=self.backend_name,
                ok=False,
                detail=f"MongoDB 连接失败: {exc}",
                stats={"database": self._db_name},
            )

    async def aclose(self) -> None:
        if self._owns_client and self._client is not None:
            close_fn = getattr(self._client, "aclose", None) or getattr(self._client, "close", None)
            if callable(close_fn):
                res = close_fn()
                if hasattr(res, "__await__"):
                    await res
