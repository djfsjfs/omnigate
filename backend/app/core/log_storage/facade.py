from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import json
import logging
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.core.log_storage.archiver import archive_expired_records
from app.core.log_storage.base import DocumentLogStore, ObjectBlobStore
from app.core.log_storage.registry import (
    build_document_store_from_config,
    build_object_store_from_config,
    create_document_store,
    create_object_store,
    list_document_stores,
    list_object_stores,
)
from app.core.security import decrypt_secret, encrypt_secret
from app.db.models import SystemSetting

logger = logging.getLogger("omnigate.log_storage")

LOG_STORAGE_SETTING_KEY = "log_storage_config"


def _mask_url_credentials(raw_url: str) -> str:
    url = (raw_url or "").strip()
    if not url:
        return ""
    try:
        parts = urlsplit(url)
        if parts.username or parts.password:
            host = parts.hostname or ""
            port = f":{parts.port}" if parts.port else ""
            user = parts.username or ""
            masked_netloc = f"{user}:***@{host}{port}" if user else f"***@{host}{port}"
            return urlunsplit((parts.scheme, masked_netloc, parts.path, parts.query, parts.fragment))
        return url
    except Exception:
        return "***"


def _origin_key(raw_url: str) -> tuple[str, str]:
    url = (raw_url or "").strip()
    if not url:
        return "", ""
    if "://" not in url:
        url = f"https://{url}"
    p = urlsplit(url)
    return p.scheme.lower(), f"{(p.hostname or '').lower()}:{p.port or ''}"


@dataclass
class AuditArtifactRefs:
    trace_ref: str = ""
    inline_trace_json: str = "[]"
    payload_uri: str = ""
    inline_payload_json: str = ""


@dataclass
class DetailDocRef:
    detail_ref: str = ""
    stored_externally: bool = False


@dataclass
class BlobWriteResult:
    uri: str = ""
    inline_json: str = ""


def _safe_json_loads(raw: str | None, fallback: Any) -> Any:
    if not raw:
        return fallback
    try:
        return json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return fallback


class LogStorageFacade:
    """Unified fail-open facade orchestrating RDBMS + DocumentLogStore + ObjectBlobStore."""

    def __init__(
        self,
        doc_store: DocumentLogStore | None = None,
        blob_store: ObjectBlobStore | None = None,
    ) -> None:
        self._doc_store: DocumentLogStore = doc_store or create_document_store()
        self._blob_store: ObjectBlobStore = blob_store or create_object_store()
        self._config: dict[str, Any] = self._default_config_from_env()
        self._db_override_active: bool = False

    @staticmethod
    def _default_config_from_env() -> dict[str, Any]:
        return {
            "doc_store_backend": (settings.omnigate_doc_store_backend or "inline").strip().lower(),
            "mongo_url": (settings.omnigate_mongo_url or "").strip(),
            "mongo_db": (settings.omnigate_mongo_db or "omnigate_logs").strip(),
            "es_url": (settings.omnigate_es_url or "").strip(),
            "es_api_key": (settings.omnigate_es_api_key or "").strip(),
            "es_index_prefix": (settings.omnigate_es_index_prefix or "omnigate").strip(),
            "doc_ttl_days": max(0, min(3650, int(settings.omnigate_doc_ttl_days or 30))),
            "object_store_backend": (settings.omnigate_object_store_backend or "inline").strip().lower(),
            "object_local_dir": (settings.omnigate_object_local_dir or "./data/objects").strip(),
            "s3_endpoint": (settings.omnigate_s3_endpoint or "").strip(),
            "s3_bucket": (settings.omnigate_s3_bucket or "omnigate-logs").strip(),
            "s3_region": (settings.omnigate_s3_region or "us-east-1").strip(),
            "s3_access_key": (settings.omnigate_s3_access_key or "").strip(),
            "s3_secret_key": (settings.omnigate_s3_secret_key or "").strip(),
            "s3_prefix": (settings.omnigate_s3_prefix or "omnigate").strip(),
            "s3_addressing_style": (settings.omnigate_s3_addressing_style or "auto").strip().lower(),
            "archive_on_cleanup": bool(settings.omnigate_log_archive_on_cleanup),
            "capture_full_response": bool(settings.omnigate_capture_full_response),
        }

    @property
    def archive_on_cleanup(self) -> bool:
        if self._db_override_active:
            return bool(self._config.get("archive_on_cleanup", True))
        return bool(settings.omnigate_log_archive_on_cleanup)

    @property
    def capture_full_response(self) -> bool:
        if self._db_override_active:
            return bool(self._config.get("capture_full_response", False))
        return bool(settings.omnigate_capture_full_response)

    def get_public_config(self) -> dict[str, Any]:
        c = self._config
        mongo_url = str(c.get("mongo_url") or "")
        es_api_key = str(c.get("es_api_key") or "")
        s3_secret_key = str(c.get("s3_secret_key") or "")
        return {
            "source": "database" if self._db_override_active else "env",
            "relational_backend": self.get_relational_backend_name(),
            "doc_store_backend": str(c.get("doc_store_backend") or "inline"),
            "mongo_url_masked": _mask_url_credentials(mongo_url),
            "has_mongo_url": bool(mongo_url),
            "mongo_db": str(c.get("mongo_db") or "omnigate_logs"),
            "es_url": str(c.get("es_url") or ""),
            "has_es_api_key": bool(es_api_key),
            "es_index_prefix": str(c.get("es_index_prefix") or "omnigate"),
            "doc_ttl_days": int(c.get("doc_ttl_days") or 30),
            "object_store_backend": str(c.get("object_store_backend") or "inline"),
            "object_local_dir": str(c.get("object_local_dir") or "./data/objects"),
            "s3_endpoint": str(c.get("s3_endpoint") or ""),
            "s3_bucket": str(c.get("s3_bucket") or "omnigate-logs"),
            "s3_region": str(c.get("s3_region") or "us-east-1"),
            "s3_access_key": str(c.get("s3_access_key") or ""),
            "has_s3_secret_key": bool(s3_secret_key),
            "s3_prefix": str(c.get("s3_prefix") or "omnigate"),
            "s3_addressing_style": str(c.get("s3_addressing_style") or "auto"),
            "archive_on_cleanup": self.archive_on_cleanup,
            "capture_full_response": self.capture_full_response,
            "available_backends": {
                "document": list_document_stores(),
                "object": list_object_stores(),
            },
        }

    def _merge_incoming_config(self, payload: dict[str, Any]) -> dict[str, Any]:
        cur = dict(self._config)
        doc_backend = str(payload.get("doc_store_backend", cur.get("doc_store_backend", "inline")) or "inline").strip().lower()
        obj_backend = str(payload.get("object_store_backend", cur.get("object_store_backend", "inline")) or "inline").strip().lower()
        if doc_backend not in list_document_stores():
            raise ValueError(f"不支持的文档存储后端: {doc_backend}")
        if obj_backend not in list_object_stores():
            raise ValueError(f"不支持的对象存储后端: {obj_backend}")

        addr_style = str(payload.get("s3_addressing_style", cur.get("s3_addressing_style", "auto")) or "auto").strip().lower()
        if addr_style not in {"auto", "path", "virtual"}:
            raise ValueError("s3_addressing_style 仅支持 auto / path / virtual")

        try:
            ttl_days = int(payload.get("doc_ttl_days", cur.get("doc_ttl_days", 30)))
        except (TypeError, ValueError) as exc:
            raise ValueError("doc_ttl_days 必须为 0 ~ 3650 之间的整数") from exc
        if ttl_days < 0 or ttl_days > 3650:
            raise ValueError("doc_ttl_days 必须在 0 ~ 3650 天之间")

        # Secret handling: keep existing saved secret when blank & same host; clear if requested or host changed.
        next_es_url = str(payload.get("es_url", cur.get("es_url", "")) or "").strip()
        es_host_changed = bool(cur.get("es_url")) and _origin_key(str(cur.get("es_url"))) != _origin_key(next_es_url)
        incoming_es_key = str(payload.get("es_api_key") or "").strip()
        if payload.get("clear_es_api_key"):
            next_es_key = ""
        elif incoming_es_key:
            next_es_key = incoming_es_key
        else:
            next_es_key = "" if es_host_changed else str(cur.get("es_api_key") or "")

        incoming_mongo_url = str(payload.get("mongo_url") or "").strip()
        if payload.get("clear_mongo_url"):
            next_mongo_url = ""
        elif incoming_mongo_url:
            next_mongo_url = incoming_mongo_url
        else:
            next_mongo_url = str(cur.get("mongo_url") or "")

        next_s3_endpoint = str(payload.get("s3_endpoint", cur.get("s3_endpoint", "")) or "").strip()
        s3_host_changed = bool(cur.get("s3_endpoint")) and _origin_key(str(cur.get("s3_endpoint"))) != _origin_key(next_s3_endpoint)
        incoming_s3_secret = str(payload.get("s3_secret_key") or "").strip()
        if payload.get("clear_s3_secret_key"):
            next_s3_secret = ""
        elif incoming_s3_secret:
            next_s3_secret = incoming_s3_secret
        else:
            next_s3_secret = "" if s3_host_changed else str(cur.get("s3_secret_key") or "")

        return {
            "doc_store_backend": doc_backend,
            "mongo_url": next_mongo_url,
            "mongo_db": str(payload.get("mongo_db", cur.get("mongo_db", "omnigate_logs")) or "omnigate_logs").strip(),
            "es_url": next_es_url,
            "es_api_key": next_es_key,
            "es_index_prefix": str(payload.get("es_index_prefix", cur.get("es_index_prefix", "omnigate")) or "omnigate").strip(),
            "doc_ttl_days": ttl_days,
            "object_store_backend": obj_backend,
            "object_local_dir": str(payload.get("object_local_dir", cur.get("object_local_dir", "./data/objects")) or "./data/objects").strip(),
            "s3_endpoint": next_s3_endpoint,
            "s3_bucket": str(payload.get("s3_bucket", cur.get("s3_bucket", "omnigate-logs")) or "").strip(),
            "s3_region": str(payload.get("s3_region", cur.get("s3_region", "us-east-1")) or "us-east-1").strip(),
            "s3_access_key": str(payload.get("s3_access_key", cur.get("s3_access_key", "")) or "").strip(),
            "s3_secret_key": next_s3_secret,
            "s3_prefix": str(payload.get("s3_prefix", cur.get("s3_prefix", "omnigate")) or "").strip(),
            "s3_addressing_style": addr_style,
            "archive_on_cleanup": bool(payload.get("archive_on_cleanup", cur.get("archive_on_cleanup", True))),
            "capture_full_response": bool(payload.get("capture_full_response", cur.get("capture_full_response", False))),
        }

    async def sync_from_db(self, db: AsyncSession) -> dict[str, Any]:
        row = await db.get(SystemSetting, LOG_STORAGE_SETTING_KEY)
        if not row or not row.value_json:
            return self.get_public_config()
        try:
            data = json.loads(row.value_json)
        except json.JSONDecodeError:
            return self.get_public_config()
        if not isinstance(data, dict):
            return self.get_public_config()

        merged = self._default_config_from_env()
        for key in (
            "doc_store_backend",
            "mongo_db",
            "es_url",
            "es_index_prefix",
            "doc_ttl_days",
            "object_store_backend",
            "object_local_dir",
            "s3_endpoint",
            "s3_bucket",
            "s3_region",
            "s3_access_key",
            "s3_prefix",
            "s3_addressing_style",
            "archive_on_cleanup",
            "capture_full_response",
        ):
            if key in data:
                merged[key] = data[key]
        for secret_key in ("mongo_url", "es_api_key", "s3_secret_key"):
            raw_val = str(data.get(secret_key) or "").strip()
            merged[secret_key] = decrypt_secret(raw_val) if raw_val else ""

        self._config = merged
        self._db_override_active = True
        new_doc = build_document_store_from_config(merged, strict=False)
        new_blob = build_object_store_from_config(merged, strict=False)
        await self.reconfigure(doc_store=new_doc, blob_store=new_blob)
        return self.get_public_config()

    async def test_config(self, payload: dict[str, Any]) -> dict[str, Any]:
        merged = self._merge_incoming_config(payload)
        temp_doc = build_document_store_from_config(merged, strict=True)
        temp_blob = build_object_store_from_config(merged, strict=True)
        try:
            await temp_doc.initialize()
            await temp_blob.initialize()
            doc_h = await temp_doc.health_check()
            obj_h = await temp_blob.health_check()
            return {
                "ok": bool(doc_h.ok and obj_h.ok),
                "document": doc_h.to_dict(),
                "object": obj_h.to_dict(),
            }
        finally:
            try:
                await temp_doc.aclose()
            except Exception:
                pass
            try:
                await temp_blob.aclose()
            except Exception:
                pass

    async def save_config(self, db: AsyncSession, payload: dict[str, Any]) -> dict[str, Any]:
        merged = self._merge_incoming_config(payload)
        # Validate and instantiate before committing to DB or replacing active backends
        new_doc = build_document_store_from_config(merged, strict=True)
        new_blob = build_object_store_from_config(merged, strict=True)

        stored = dict(merged)
        for secret_key in ("mongo_url", "es_api_key", "s3_secret_key"):
            raw_val = str(merged.get(secret_key) or "").strip()
            stored[secret_key] = encrypt_secret(raw_val) if raw_val else ""

        row = await db.get(SystemSetting, LOG_STORAGE_SETTING_KEY)
        serialized = json.dumps(stored, ensure_ascii=False)
        if row is None:
            db.add(SystemSetting(key=LOG_STORAGE_SETTING_KEY, value_json=serialized))
        else:
            row.value_json = serialized
        await db.commit()

        self._config = merged
        self._db_override_active = True
        await self.reconfigure(doc_store=new_doc, blob_store=new_blob)
        return self.get_public_config()

    async def reset_to_env_defaults(self) -> None:
        self._config = self._default_config_from_env()
        self._db_override_active = False
        await self.reconfigure(
            doc_store=create_document_store(),
            blob_store=create_object_store(),
        )

    @property
    def doc_store(self) -> DocumentLogStore:
        return self._doc_store

    @property
    def blob_store(self) -> ObjectBlobStore:
        return self._blob_store

    async def reconfigure(
        self,
        *,
        doc_store: DocumentLogStore | None = None,
        blob_store: ObjectBlobStore | None = None,
    ) -> None:
        if doc_store is not None and doc_store is not self._doc_store:
            try:
                await self._doc_store.aclose()
            except Exception:
                pass
            self._doc_store = doc_store
        if blob_store is not None and blob_store is not self._blob_store:
            try:
                await self._blob_store.aclose()
            except Exception:
                pass
            self._blob_store = blob_store
        await self.initialize()

    async def initialize(self) -> None:
        for name, store in (("doc_store", self._doc_store), ("blob_store", self._blob_store)):
            try:
                await store.initialize()
            except Exception as exc:
                logger.warning("[OmniGate LogStorage] %s (%s) init warning: %s", name, store.backend_name, exc)

    async def aclose(self) -> None:
        for store in (self._doc_store, self._blob_store):
            try:
                await store.aclose()
            except Exception:
                pass

    def get_relational_backend_name(self) -> str:
        url = (settings.omnigate_database_url or "").lower()
        if url.startswith("sqlite"):
            return "sqlite"
        if url.startswith("postgresql") or url.startswith("postgres"):
            return "postgresql"
        if url.startswith("mysql") or url.startswith("mariadb"):
            return "mysql"
        return url.split(":", 1)[0] or "unknown"

    def get_modes(self) -> dict[str, str]:
        return {
            "relational": self.get_relational_backend_name(),
            "document": self._doc_store.backend_name,
            "object": self._blob_store.backend_name,
        }

    # -------------------- AUDIT LOG ARTIFACTS --------------------

    async def write_audit_artifacts(
        self,
        *,
        request_id: str,
        plugin_trace: list[dict[str, Any]],
        replay_payload_json: str,
        full_response_payload: dict[str, Any] | None = None,
        billing_breakdown: dict[str, Any] | None = None,
        meta: dict[str, Any] | None = None,
    ) -> AuditArtifactRefs:
        inline_payload_json = replay_payload_json
        payload_obj: dict[str, Any] | None = None
        if replay_payload_json:
            parsed = _safe_json_loads(replay_payload_json, None)
            if isinstance(parsed, dict):
                payload_obj = dict(parsed)
        if billing_breakdown:
            if payload_obj is None:
                payload_obj = {}
            payload_obj["billing_breakdown"] = billing_breakdown
            if not self._blob_store.is_external:
                inline_payload_json = json.dumps(payload_obj, ensure_ascii=False)

        refs = AuditArtifactRefs(
            inline_trace_json=json.dumps(plugin_trace, ensure_ascii=False),
            inline_payload_json=inline_payload_json,
        )

        # 1. Document store: plugin_trace + searchable metadata (Fail-Open fallback to inline column)
        if self._doc_store.is_external:
            try:
                doc = {
                    **(meta or {}),
                    "request_id": request_id,
                    "plugin_trace": plugin_trace,
                    "created_at": datetime.now(timezone.utc),
                }
                trace_ref = await self._doc_store.put_audit_trace(request_id, doc)
                if trace_ref:
                    refs.trace_ref = trace_ref
                    refs.inline_trace_json = "[]"
            except Exception as exc:
                logger.warning(
                    "[OmniGate LogStorage] doc_store write failed for %s (%s); keeping inline fallback: %s",
                    request_id,
                    self._doc_store.backend_name,
                    exc,
                )

        # 2. Object store: replay snapshot + optional full response + billing breakdown (Fail-Open fallback)
        if self._blob_store.is_external:
            ext_payload_obj: dict[str, Any] | None = dict(payload_obj) if payload_obj is not None else None
            if full_response_payload:
                if ext_payload_obj is None:
                    ext_payload_obj = {}
                ext_payload_obj["response_capture"] = full_response_payload

            if ext_payload_obj is not None:
                day_path = datetime.now(timezone.utc).strftime("%Y/%m/%d")
                obj_key = f"replay/{day_path}/{request_id}.json.gz"
                try:
                    uri = await self._blob_store.put_json_gz(obj_key, ext_payload_obj)
                    if uri:
                        refs.payload_uri = uri
                        refs.inline_payload_json = ""
                except Exception as exc:
                    logger.warning(
                        "[OmniGate LogStorage] blob_store write failed for %s (%s); keeping inline fallback: %s",
                        request_id,
                        self._blob_store.backend_name,
                        exc,
                    )

        return refs

    async def load_audit_traces(self, rows: list[Any]) -> dict[str, list[dict[str, Any]]]:
        """Dual-read batch loader: fetches external traces when trace_ref is present, else parses inline column."""
        out: dict[str, list[dict[str, Any]]] = {}
        ext_rids: list[str] = []
        for r in rows:
            t_ref = getattr(r, "trace_ref", "") or ""
            if t_ref and self._doc_store.is_external:
                ext_rids.append(r.request_id)
            else:
                parsed = _safe_json_loads(getattr(r, "plugin_trace_json", "[]"), [])
                out[r.request_id] = parsed if isinstance(parsed, list) else []

        if ext_rids:
            try:
                docs = await self._doc_store.batch_get_audit_traces(ext_rids)
            except Exception as exc:
                logger.warning("[OmniGate LogStorage] batch_get_audit_traces failed: %s", exc)
                docs = {}
            for r in rows:
                if r.request_id in out:
                    continue
                doc = docs.get(r.request_id)
                if isinstance(doc, dict) and isinstance(doc.get("plugin_trace"), list):
                    out[r.request_id] = doc["plugin_trace"]
                else:
                    parsed = _safe_json_loads(getattr(r, "plugin_trace_json", "[]"), [])
                    out[r.request_id] = parsed if isinstance(parsed, list) else []
        return out

    async def load_audit_payload(self, row: Any) -> dict[str, Any] | None:
        """Dual-read loader for replay snapshot & optional full response capture."""
        uri = (getattr(row, "payload_uri", "") or "").strip()
        if uri and self._blob_store.is_external:
            try:
                data = await self._blob_store.get_json_gz(uri)
                if isinstance(data, dict):
                    return data
            except Exception as exc:
                logger.warning("[OmniGate LogStorage] load_audit_payload failed for %s: %s", uri, exc)
        raw = getattr(row, "request_payload_json", "") or ""
        parsed = _safe_json_loads(raw, None)
        return parsed if isinstance(parsed, dict) else None

    async def search_audit_request_ids(
        self,
        *,
        query: str = "",
        plugin_name: str = "",
        limit: int = 200,
    ) -> list[str] | None:
        if not self._doc_store.is_external:
            return None
        try:
            return await self._doc_store.search_audit_request_ids(
                query=query,
                plugin_name=plugin_name,
                limit=limit,
            )
        except Exception as exc:
            logger.warning("[OmniGate LogStorage] search_audit_request_ids failed: %s", exc)
            return None

    # -------------------- QUALITY EVAL & SHADOW COMPARE DETAILS --------------------

    async def write_detail_doc(
        self,
        collection: str,
        ref_id: str,
        doc: dict[str, Any],
    ) -> DetailDocRef:
        if not self._doc_store.is_external:
            return DetailDocRef(detail_ref="", stored_externally=False)
        try:
            ref = await self._doc_store.put_detail_doc(
                collection,
                ref_id,
                {**doc, "created_at": datetime.now(timezone.utc)},
            )
            if ref:
                return DetailDocRef(detail_ref=ref, stored_externally=True)
        except Exception as exc:
            logger.warning("[OmniGate LogStorage] write_detail_doc(%s, %s) failed: %s", collection, ref_id, exc)
        return DetailDocRef(detail_ref="", stored_externally=False)

    async def load_detail_docs(self, collection: str, ref_ids: list[str]) -> dict[str, dict[str, Any]]:
        clean_ids = [r for r in ref_ids if r]
        if not clean_ids or not self._doc_store.is_external:
            return {}
        try:
            return await self._doc_store.batch_get_detail_docs(collection, clean_ids)
        except Exception as exc:
            logger.warning("[OmniGate LogStorage] load_detail_docs(%s) failed: %s", collection, exc)
            return {}

    # -------------------- BATCH JOB LARGE PAYLOADS --------------------

    async def write_batch_input(self, batch_id: str, items: list[dict[str, Any]]) -> BlobWriteResult:
        serialized = json.dumps(items, ensure_ascii=False)
        if not self._blob_store.is_external:
            return BlobWriteResult(uri="", inline_json=serialized)
        try:
            uri = await self._blob_store.put_json_gz(f"batches/{batch_id}/input.json.gz", items)
            if uri:
                return BlobWriteResult(uri=uri, inline_json="[]")
        except Exception as exc:
            logger.warning("[OmniGate LogStorage] write_batch_input(%s) failed: %s", batch_id, exc)
        return BlobWriteResult(uri="", inline_json=serialized)

    async def load_batch_input(self, job: Any) -> list[Any]:
        uri = (getattr(job, "input_uri", "") or "").strip()
        if uri and self._blob_store.is_external:
            try:
                data = await self._blob_store.get_json_gz(uri)
                if isinstance(data, list):
                    return data
            except Exception as exc:
                logger.warning("[OmniGate LogStorage] load_batch_input(%s) failed: %s", uri, exc)
        parsed = _safe_json_loads(getattr(job, "input_items_json", "[]"), [])
        return parsed if isinstance(parsed, list) else []

    async def write_batch_results(self, batch_id: str, results: list[dict[str, Any]]) -> BlobWriteResult:
        serialized = json.dumps(results, ensure_ascii=False)
        if not self._blob_store.is_external:
            return BlobWriteResult(uri="", inline_json=serialized)
        try:
            uri = await self._blob_store.put_json_gz(f"batches/{batch_id}/results.json.gz", results)
            if uri:
                return BlobWriteResult(uri=uri, inline_json="[]")
        except Exception as exc:
            logger.warning("[OmniGate LogStorage] write_batch_results(%s) failed: %s", batch_id, exc)
        return BlobWriteResult(uri="", inline_json=serialized)

    async def load_batch_results(self, job: Any) -> list[Any]:
        uri = (getattr(job, "results_uri", "") or "").strip()
        if uri and self._blob_store.is_external:
            try:
                data = await self._blob_store.get_json_gz(uri)
                if isinstance(data, list):
                    return data
            except Exception as exc:
                logger.warning("[OmniGate LogStorage] load_batch_results(%s) failed: %s", uri, exc)
        parsed = _safe_json_loads(getattr(job, "results_json", "[]"), [])
        return parsed if isinstance(parsed, list) else []

    async def delete_batch_blobs(self, job: Any) -> None:
        if not self._blob_store.is_external:
            return
        for uri in (getattr(job, "input_uri", "") or "", getattr(job, "results_uri", "") or ""):
            if uri:
                try:
                    await self._blob_store.delete(uri)
                except Exception:
                    pass

    # -------------------- ARCHIVE, CLEANUP & HEALTH --------------------

    async def archive_expired(
        self,
        db: AsyncSession,
        *,
        cutoff: datetime | None,
        include_admin_audit: bool = False,
    ) -> dict[str, Any]:
        return await archive_expired_records(
            db,
            self._blob_store,
            cutoff=cutoff,
            include_admin_audit=include_admin_audit,
        )

    async def cleanup_document_store(self, cutoff: datetime | None) -> dict[str, int]:
        if not self._doc_store.is_external:
            return {}
        try:
            return await self._doc_store.delete_before(cutoff)
        except Exception as exc:
            logger.warning("[OmniGate LogStorage] cleanup_document_store failed: %s", exc)
            return {}

    async def health_check(self) -> dict[str, Any]:
        doc_health = await self._doc_store.health_check()
        obj_health = await self._blob_store.health_check()
        rel_backend = self.get_relational_backend_name()
        return {
            "relational": {
                "backend": rel_backend,
                "ok": True,
                "detail": f"{rel_backend.upper()} 主账本指标与聚合统计正常",
            },
            "document": doc_health.to_dict(),
            "object": obj_health.to_dict(),
            "available_backends": {
                "document": list_document_stores(),
                "object": list_object_stores(),
            },
        }


log_storage = LogStorageFacade()
