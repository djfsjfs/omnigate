from __future__ import annotations

from datetime import datetime, timezone
import logging
from typing import Any
from urllib.parse import quote

import httpx

from app.core.log_storage.base import DocumentLogStore, StorageHealth

logger = logging.getLogger("omnigate.log_storage.es")


class ElasticsearchDocumentStore(DocumentLogStore):
    """Zero-extra-dependency Elasticsearch / OpenSearch async REST document store using httpx."""

    backend_name = "elasticsearch"
    is_external = True

    _COLLECTIONS = ("audit_traces", "quality_eval_details", "shadow_compare_details")

    def __init__(
        self,
        es_url: str,
        *,
        api_key: str = "",
        index_prefix: str = "omnigate",
        timeout_sec: float = 5.0,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self._base_url = es_url.rstrip("/")
        self._api_key = (api_key or "").strip()
        self._index_prefix = (index_prefix or "omnigate").strip().lower()
        self._owns_client = client is None
        headers = {"Content-Type": "application/json", "Accept": "application/json"}
        if self._api_key:
            if self._api_key.lower().startswith(("apikey ", "bearer ", "basic ")):
                headers["Authorization"] = self._api_key
            else:
                headers["Authorization"] = f"ApiKey {self._api_key}"
        self._client = client or httpx.AsyncClient(
            base_url=self._base_url,
            headers=headers,
            timeout=httpx.Timeout(timeout_sec, connect=min(3.0, timeout_sec)),
        )

    @staticmethod
    def _normalize_iso(value: Any) -> tuple[str, datetime]:
        if isinstance(value, datetime):
            dt = value if value.tzinfo else value.replace(tzinfo=timezone.utc)
            return dt.isoformat(), dt
        if isinstance(value, str) and value:
            try:
                dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
                dt = dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
                return dt.isoformat(), dt
            except ValueError:
                pass
        now = datetime.now(timezone.utc)
        return now.isoformat(), now

    def _index_for(self, collection: str, dt: datetime | None = None) -> str:
        col = collection.replace("_", "-")
        stamp = (dt or datetime.now(timezone.utc)).strftime("%Y.%m")
        return f"{self._index_prefix}-{col}-{stamp}"

    def _pattern_for(self, collection: str) -> str:
        col = collection.replace("_", "-")
        return f"{self._index_prefix}-{col}-*"

    async def put_audit_trace(self, request_id: str, doc: dict[str, Any]) -> str:
        iso, dt = self._normalize_iso(doc.get("created_at"))
        index_name = self._index_for("audit_traces", dt)
        payload = {**doc, "ref_id": request_id, "request_id": request_id, "created_at": iso}
        resp = await self._client.put(f"/{quote(index_name, safe='')}/_doc/{quote(request_id, safe='')}", json=payload)
        resp.raise_for_status()
        return f"es://{index_name}/{request_id}"

    async def get_audit_trace(self, request_id: str) -> dict[str, Any] | None:
        docs = await self.batch_get_audit_traces([request_id])
        return docs.get(request_id)

    async def batch_get_audit_traces(self, request_ids: list[str]) -> dict[str, dict[str, Any]]:
        if not request_ids:
            return {}
        pattern = self._pattern_for("audit_traces")
        resp = await self._client.post(
            f"/{quote(pattern, safe='*')}/_search",
            json={
                "size": len(request_ids),
                "query": {"terms": {"request_id.keyword": list(request_ids)}},
            },
        )
        if resp.status_code == 404:
            return {}
        resp.raise_for_status()
        hits = ((resp.json() or {}).get("hits") or {}).get("hits") or []
        out: dict[str, dict[str, Any]] = {}
        for h in hits:
            src = h.get("_source")
            if isinstance(src, dict):
                rid = str(src.get("request_id") or h.get("_id") or "")
                if rid:
                    out[rid] = src
        return out

    async def search_audit_request_ids(
        self,
        *,
        query: str = "",
        plugin_name: str = "",
        limit: int = 200,
    ) -> list[str] | None:
        must: list[dict[str, Any]] = []
        if plugin_name.strip():
            must.append({"term": {"plugin_trace.plugin.keyword": plugin_name.strip()}})
        q_clean = query.strip()
        if q_clean:
            must.append(
                {
                    "multi_match": {
                        "query": q_clean,
                        "fields": ["prompt_preview", "blocked_message", "plugin_trace.detail", "plugin_trace.plugin"],
                    }
                }
            )
        body: dict[str, Any] = {
            "size": max(1, min(500, limit)),
            "_source": ["request_id"],
            "sort": [{"created_at": {"order": "desc"}}],
            "query": {"bool": {"must": must}} if must else {"match_all": {}},
        }
        pattern = self._pattern_for("audit_traces")
        resp = await self._client.post(f"/{quote(pattern, safe='*')}/_search", json=body)
        if resp.status_code == 404:
            return []
        resp.raise_for_status()
        hits = ((resp.json() or {}).get("hits") or {}).get("hits") or []
        return [
            str((h.get("_source") or {}).get("request_id") or h.get("_id") or "")
            for h in hits
            if (h.get("_source") or {}).get("request_id") or h.get("_id")
        ]

    async def put_detail_doc(self, collection: str, ref_id: str, doc: dict[str, Any]) -> str:
        col = collection if collection in self._COLLECTIONS else "audit_traces"
        iso, dt = self._normalize_iso(doc.get("created_at"))
        index_name = self._index_for(col, dt)
        payload = {**doc, "ref_id": ref_id, "created_at": iso}
        resp = await self._client.put(f"/{quote(index_name, safe='')}/_doc/{quote(ref_id, safe='')}", json=payload)
        resp.raise_for_status()
        return f"es://{index_name}/{ref_id}"

    async def get_detail_doc(self, collection: str, ref_id: str) -> dict[str, Any] | None:
        docs = await self.batch_get_detail_docs(collection, [ref_id])
        return docs.get(ref_id)

    async def batch_get_detail_docs(self, collection: str, ref_ids: list[str]) -> dict[str, dict[str, Any]]:
        if not ref_ids:
            return {}
        col = collection if collection in self._COLLECTIONS else "audit_traces"
        pattern = self._pattern_for(col)
        resp = await self._client.post(
            f"/{quote(pattern, safe='*')}/_search",
            json={
                "size": len(ref_ids),
                "query": {"terms": {"ref_id.keyword": list(ref_ids)}},
            },
        )
        if resp.status_code == 404:
            return {}
        resp.raise_for_status()
        hits = ((resp.json() or {}).get("hits") or {}).get("hits") or []
        out: dict[str, dict[str, Any]] = {}
        for h in hits:
            src = h.get("_source")
            if isinstance(src, dict):
                ref = str(src.get("ref_id") or h.get("_id") or "")
                if ref:
                    out[ref] = src
        return out

    async def delete_before(self, cutoff: datetime | None) -> dict[str, int]:
        deleted: dict[str, int] = {}
        query: dict[str, Any]
        if cutoff is None:
            query = {"match_all": {}}
        else:
            iso, _ = self._normalize_iso(cutoff)
            query = {"range": {"created_at": {"lt": iso}}}
        for col in self._COLLECTIONS:
            pattern = self._pattern_for(col)
            resp = await self._client.post(
                f"/{quote(pattern, safe='*')}/_delete_by_query",
                params={"conflicts": "proceed", "ignore_unavailable": "true"},
                json={"query": query},
            )
            if resp.status_code == 404:
                deleted[col] = 0
                continue
            resp.raise_for_status()
            deleted[col] = int((resp.json() or {}).get("deleted", 0) or 0)
        return deleted

    async def health_check(self) -> StorageHealth:
        try:
            resp = await self._client.get("/_cluster/health")
            resp.raise_for_status()
            data = resp.json() or {}
            cluster_status = str(data.get("status") or "unknown")
            return StorageHealth(
                backend=self.backend_name,
                ok=cluster_status in {"green", "yellow", "ok"},
                detail=f"Elasticsearch/OpenSearch 集群状态: {cluster_status}",
                stats={
                    "cluster_name": data.get("cluster_name", ""),
                    "status": cluster_status,
                    "index_prefix": self._index_prefix,
                },
            )
        except Exception as exc:
            return StorageHealth(
                backend=self.backend_name,
                ok=False,
                detail=f"Elasticsearch/OpenSearch 连接失败: {exc}",
                stats={"index_prefix": self._index_prefix},
            )

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()
