from __future__ import annotations

from app.core.log_storage.base import DocumentLogStore, ObjectBlobStore, StorageHealth
from app.core.log_storage.blob_inline import InlineBlobStore
from app.core.log_storage.blob_local import LocalFsBlobStore
from app.core.log_storage.blob_s3 import S3ObjectBlobStore
from app.core.log_storage.doc_es import ElasticsearchDocumentStore
from app.core.log_storage.doc_inline import InlineDocumentStore
from app.core.log_storage.doc_mongo import MongoDocumentStore
from app.core.log_storage.facade import AuditArtifactRefs, BlobWriteResult, DetailDocRef, LogStorageFacade, log_storage
from app.core.log_storage.registry import (
    create_document_store,
    create_object_store,
    list_document_stores,
    list_object_stores,
    register_document_store,
    register_object_store,
)

__all__ = [
    "AuditArtifactRefs",
    "BlobWriteResult",
    "DetailDocRef",
    "DocumentLogStore",
    "ElasticsearchDocumentStore",
    "InlineBlobStore",
    "InlineDocumentStore",
    "LocalFsBlobStore",
    "LogStorageFacade",
    "MongoDocumentStore",
    "ObjectBlobStore",
    "S3ObjectBlobStore",
    "StorageHealth",
    "create_document_store",
    "create_object_store",
    "list_document_stores",
    "list_object_stores",
    "log_storage",
    "register_document_store",
    "register_object_store",
]
