from __future__ import annotations

from collections.abc import Callable
import logging

from app.config import settings
from app.core.log_storage.base import DocumentLogStore, ObjectBlobStore
from app.core.log_storage.blob_inline import InlineBlobStore
from app.core.log_storage.blob_local import LocalFsBlobStore
from app.core.log_storage.blob_s3 import S3ObjectBlobStore
from app.core.log_storage.doc_es import ElasticsearchDocumentStore
from app.core.log_storage.doc_inline import InlineDocumentStore
from app.core.log_storage.doc_mongo import MongoDocumentStore

logger = logging.getLogger("omnigate.log_storage.registry")

DocumentStoreFactory = Callable[[], DocumentLogStore]
ObjectStoreFactory = Callable[[], ObjectBlobStore]

_DOC_STORE_REGISTRY: dict[str, DocumentStoreFactory] = {}
_OBJECT_STORE_REGISTRY: dict[str, ObjectStoreFactory] = {}


def register_document_store(name: str, factory: DocumentStoreFactory) -> None:
    key = (name or "").strip().lower()
    if not key:
        raise ValueError("文档存储后端名称不能为空")
    _DOC_STORE_REGISTRY[key] = factory


def register_object_store(name: str, factory: ObjectStoreFactory) -> None:
    key = (name or "").strip().lower()
    if not key:
        raise ValueError("对象存储后端名称不能为空")
    _OBJECT_STORE_REGISTRY[key] = factory


def list_document_stores() -> list[str]:
    return sorted(_DOC_STORE_REGISTRY.keys())


def list_object_stores() -> list[str]:
    return sorted(_OBJECT_STORE_REGISTRY.keys())


def _build_inline_doc() -> DocumentLogStore:
    return InlineDocumentStore()


def _build_mongo_doc() -> DocumentLogStore:
    url = (settings.omnigate_mongo_url or "").strip()
    if not url:
        raise ValueError("启用 mongodb 文档后端前请配置 OMNIGATE_MONGO_URL")
    return MongoDocumentStore(
        mongo_url=url,
        db_name=settings.omnigate_mongo_db,
        ttl_days=settings.omnigate_doc_ttl_days,
    )


def _build_es_doc() -> DocumentLogStore:
    url = (settings.omnigate_es_url or "").strip()
    if not url:
        raise ValueError("启用 elasticsearch 文档后端前请配置 OMNIGATE_ES_URL")
    return ElasticsearchDocumentStore(
        es_url=url,
        api_key=settings.omnigate_es_api_key,
        index_prefix=settings.omnigate_es_index_prefix,
    )


def _build_inline_blob() -> ObjectBlobStore:
    return InlineBlobStore()


def _build_local_blob() -> ObjectBlobStore:
    return LocalFsBlobStore(base_dir=settings.omnigate_object_local_dir)


def _build_s3_blob() -> ObjectBlobStore:
    return S3ObjectBlobStore(
        endpoint=settings.omnigate_s3_endpoint,
        bucket=settings.omnigate_s3_bucket,
        access_key=settings.omnigate_s3_access_key,
        secret_key=settings.omnigate_s3_secret_key,
        region=settings.omnigate_s3_region,
        prefix=settings.omnigate_s3_prefix,
        addressing_style=settings.omnigate_s3_addressing_style,
    )


# Register built-in pluggable backends
register_document_store("inline", _build_inline_doc)
register_document_store("mongodb", _build_mongo_doc)
register_document_store("elasticsearch", _build_es_doc)

register_object_store("inline", _build_inline_blob)
register_object_store("local", _build_local_blob)
register_object_store("s3", _build_s3_blob)


def build_document_store_from_config(cfg: dict[str, object], *, strict: bool = False) -> DocumentLogStore:
    name = str(cfg.get("doc_store_backend") or "inline").strip().lower()
    if name == "inline":
        return InlineDocumentStore()
    if name == "mongodb":
        url = str(cfg.get("mongo_url") or "").strip()
        if not url:
            if strict:
                raise ValueError("启用 mongodb 文档后端前请填写 MongoDB 连接地址 (mongo_url)")
            return InlineDocumentStore()
        try:
            return MongoDocumentStore(
                mongo_url=url,
                db_name=str(cfg.get("mongo_db") or "omnigate_logs").strip() or "omnigate_logs",
                ttl_days=int(cfg.get("doc_ttl_days") or 30),
            )
        except Exception as exc:
            if strict:
                raise
            logger.warning("[OmniGate LogStorage] mongodb init failed (%s), falling back to inline", exc)
            return InlineDocumentStore()
    if name == "elasticsearch":
        url = str(cfg.get("es_url") or "").strip()
        if not url:
            if strict:
                raise ValueError("启用 elasticsearch 文档后端前请填写 Elasticsearch / OpenSearch 地址 (es_url)")
            return InlineDocumentStore()
        try:
            return ElasticsearchDocumentStore(
                es_url=url,
                api_key=str(cfg.get("es_api_key") or "").strip(),
                index_prefix=str(cfg.get("es_index_prefix") or "omnigate").strip() or "omnigate",
            )
        except Exception as exc:
            if strict:
                raise
            logger.warning("[OmniGate LogStorage] elasticsearch init failed (%s), falling back to inline", exc)
            return InlineDocumentStore()
    return create_document_store(name, strict=strict)


def build_object_store_from_config(cfg: dict[str, object], *, strict: bool = False) -> ObjectBlobStore:
    name = str(cfg.get("object_store_backend") or "inline").strip().lower()
    if name == "inline":
        return InlineBlobStore()
    if name == "local":
        from pathlib import Path

        raw_dir = str(cfg.get("object_local_dir") or "./data/objects").strip() or "./data/objects"
        if "\x00" in raw_dir:
            raise ValueError("本地对象存储目录包含非法字符")
        resolved = Path(raw_dir).resolve()
        # Prevent pointing object_local_dir at filesystem root or system directories (DoS via os.walk)
        if resolved == resolved.parent or len(resolved.parts) <= 2 and resolved.anchor:
            raise ValueError("安全策略拦截：本地对象存储目录不能指向磁盘根目录或顶层系统目录")
        return LocalFsBlobStore(base_dir=str(resolved))
    if name == "s3":
        endpoint = str(cfg.get("s3_endpoint") or "").strip()
        bucket = str(cfg.get("s3_bucket") or "").strip()
        if not endpoint or not bucket:
            if strict:
                raise ValueError("启用 s3 对象存储前请填写 Endpoint 与 Bucket")
            return InlineBlobStore()
        try:
            return S3ObjectBlobStore(
                endpoint=endpoint,
                bucket=bucket,
                access_key=str(cfg.get("s3_access_key") or "").strip(),
                secret_key=str(cfg.get("s3_secret_key") or "").strip(),
                region=str(cfg.get("s3_region") or "us-east-1").strip() or "us-east-1",
                prefix=str(cfg.get("s3_prefix") or "omnigate").strip(),
                addressing_style=str(cfg.get("s3_addressing_style") or "auto").strip().lower() or "auto",
            )
        except Exception as exc:
            if strict:
                raise
            logger.warning("[OmniGate LogStorage] s3 init failed (%s), falling back to inline", exc)
            return InlineBlobStore()
    return create_object_store(name, strict=strict)


def create_document_store(backend: str | None = None, *, strict: bool = False) -> DocumentLogStore:
    name = (backend if backend is not None else settings.omnigate_doc_store_backend or "inline").strip().lower()
    factory = _DOC_STORE_REGISTRY.get(name)
    if factory is None:
        if strict:
            raise ValueError(f"未注册的文档存储后端: {name}（可用: {', '.join(list_document_stores())}）")
        logger.warning("[OmniGate LogStorage] unknown doc store backend '%s', falling back to inline", name)
        return InlineDocumentStore()
    try:
        return factory()
    except Exception as exc:
        if strict:
            raise
        logger.warning("[OmniGate LogStorage] failed to init doc store '%s' (%s), falling back to inline", name, exc)
        return InlineDocumentStore()


def create_object_store(backend: str | None = None, *, strict: bool = False) -> ObjectBlobStore:
    name = (backend if backend is not None else settings.omnigate_object_store_backend or "inline").strip().lower()
    factory = _OBJECT_STORE_REGISTRY.get(name)
    if factory is None:
        if strict:
            raise ValueError(f"未注册的对象存储后端: {name}（可用: {', '.join(list_object_stores())}）")
        logger.warning("[OmniGate LogStorage] unknown object store backend '%s', falling back to inline", name)
        return InlineBlobStore()
    try:
        return factory()
    except Exception as exc:
        if strict:
            raise
        logger.warning("[OmniGate LogStorage] failed to init object store '%s' (%s), falling back to inline", name, exc)
        return InlineBlobStore()
