from __future__ import annotations

import os
import tempfile

if "OMNIGATE_DATABASE_URL" not in os.environ:
    _tmp_ls_db = os.path.join(tempfile.gettempdir(), "omnigate_test_log_storage.db")
    if os.path.exists(_tmp_ls_db):
        os.remove(_tmp_ls_db)
    os.environ["OMNIGATE_DATABASE_URL"] = f"sqlite+aiosqlite:///{_tmp_ls_db.replace(os.sep, '/')}"

from datetime import datetime, timezone
import gzip
import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from sqlalchemy import select

from app.config import settings
from app.core.log_storage import (
    DocumentLogStore,
    ElasticsearchDocumentStore,
    InlineBlobStore,
    InlineDocumentStore,
    LocalFsBlobStore,
    LogStorageFacade,
    MongoDocumentStore,
    ObjectBlobStore,
    S3ObjectBlobStore,
    StorageHealth,
    create_document_store,
    create_object_store,
    list_document_stores,
    list_object_stores,
    log_storage,
    register_document_store,
    register_object_store,
)
from app.db.database import AsyncSessionLocal
from app.db.models import AuditLog, BatchJob, QualityEvalRecord
from app.main import app


# -------------------- IN-MEMORY TEST DOUBLES --------------------


class _InMemoryDocStore(DocumentLogStore):
    backend_name = "memdoc"
    is_external = True

    def __init__(self) -> None:
        self.traces: dict[str, dict[str, Any]] = {}
        self.details: dict[str, dict[str, dict[str, Any]]] = {}

    async def put_audit_trace(self, request_id: str, doc: dict[str, Any]) -> str:
        self.traces[request_id] = dict(doc)
        return f"memdoc://audit_traces/{request_id}"

    async def get_audit_trace(self, request_id: str) -> dict[str, Any] | None:
        return self.traces.get(request_id)

    async def search_audit_request_ids(
        self,
        *,
        query: str = "",
        plugin_name: str = "",
        limit: int = 200,
    ) -> list[str] | None:
        hits: list[str] = []
        q = query.strip().lower()
        p = plugin_name.strip()
        for rid, doc in self.traces.items():
            trace = doc.get("plugin_trace") or []
            if p and not any(t.get("plugin") == p for t in trace if isinstance(t, dict)):
                continue
            if q:
                blob = json.dumps(doc, ensure_ascii=False, default=str).lower()
                if q not in blob:
                    continue
            hits.append(rid)
        return hits[:limit]

    async def put_detail_doc(self, collection: str, ref_id: str, doc: dict[str, Any]) -> str:
        self.details.setdefault(collection, {})[ref_id] = dict(doc)
        return f"memdoc://{collection}/{ref_id}"

    async def get_detail_doc(self, collection: str, ref_id: str) -> dict[str, Any] | None:
        return self.details.get(collection, {}).get(ref_id)

    async def delete_before(self, cutoff: datetime | None) -> dict[str, int]:
        if cutoff is None:
            deleted = {"audit_traces": len(self.traces)}
            self.traces.clear()
            for col, bucket in self.details.items():
                deleted[col] = len(bucket)
                bucket.clear()
            return deleted
        cutoff_utc = cutoff if cutoff.tzinfo is not None else cutoff.replace(tzinfo=timezone.utc)
        removed_traces = 0
        for rid in list(self.traces.keys()):
            raw_ts = self.traces[rid].get("created_at")
            if isinstance(raw_ts, str):
                try:
                    ts = datetime.fromisoformat(raw_ts.replace("Z", "+00:00"))
                    if ts.tzinfo is None:
                        ts = ts.replace(tzinfo=timezone.utc)
                    if ts <= cutoff_utc:
                        self.traces.pop(rid, None)
                        removed_traces += 1
                except ValueError:
                    pass
            else:
                self.traces.pop(rid, None)
                removed_traces += 1
        deleted: dict[str, int] = {"audit_traces": removed_traces}
        for col, bucket in self.details.items():
            cnt = 0
            for ref_id in list(bucket.keys()):
                raw_ts = bucket[ref_id].get("created_at")
                if isinstance(raw_ts, str):
                    try:
                        ts = datetime.fromisoformat(raw_ts.replace("Z", "+00:00"))
                        if ts.tzinfo is None:
                            ts = ts.replace(tzinfo=timezone.utc)
                        if ts <= cutoff_utc:
                            bucket.pop(ref_id, None)
                            cnt += 1
                    except ValueError:
                        pass
                else:
                    bucket.pop(ref_id, None)
                    cnt += 1
            deleted[col] = cnt
        return deleted

    async def health_check(self) -> StorageHealth:
        return StorageHealth(backend=self.backend_name, ok=True, detail="memdoc ok", stats={"traces": len(self.traces)})


class _FailingDocStore(DocumentLogStore):
    backend_name = "failing_doc"
    is_external = True

    async def put_audit_trace(self, request_id: str, doc: dict[str, Any]) -> str:
        raise RuntimeError("doc store down")

    async def get_audit_trace(self, request_id: str) -> dict[str, Any] | None:
        raise RuntimeError("doc store down")

    async def put_detail_doc(self, collection: str, ref_id: str, doc: dict[str, Any]) -> str:
        raise RuntimeError("doc store down")

    async def get_detail_doc(self, collection: str, ref_id: str) -> dict[str, Any] | None:
        raise RuntimeError("doc store down")

    async def delete_before(self, cutoff: datetime | None) -> dict[str, int]:
        raise RuntimeError("doc store down")

    async def health_check(self) -> StorageHealth:
        return StorageHealth(backend=self.backend_name, ok=False, detail="down")


class _FailingBlobStore(ObjectBlobStore):
    backend_name = "failing_blob"
    is_external = True

    async def put_bytes(self, key: str, data: bytes, *, content_type: str = "application/octet-stream") -> str:
        raise RuntimeError("blob store down")

    async def get_bytes(self, uri: str) -> bytes | None:
        raise RuntimeError("blob store down")

    async def delete(self, uri: str) -> bool:
        raise RuntimeError("blob store down")

    async def health_check(self) -> StorageHealth:
        return StorageHealth(backend=self.backend_name, ok=False, detail="down")


# -------------------- UNIT TESTS: REGISTRY & ADAPTERS --------------------


def test_registry_builtins_and_custom_registration() -> None:
    assert {"inline", "mongodb", "elasticsearch"}.issubset(set(list_document_stores()))
    assert {"inline", "local", "s3"}.issubset(set(list_object_stores()))

    register_document_store("custom_mem_doc_test", _InMemoryDocStore)
    register_object_store("custom_inline_blob_test", InlineBlobStore)

    assert isinstance(create_document_store("custom_mem_doc_test", strict=True), _InMemoryDocStore)
    assert isinstance(create_object_store("custom_inline_blob_test", strict=True), InlineBlobStore)

    # Non-strict unknown falls back to inline; strict raises
    assert isinstance(create_document_store("does_not_exist"), InlineDocumentStore)
    assert isinstance(create_object_store("does_not_exist"), InlineBlobStore)
    with pytest.raises(ValueError):
        create_document_store("does_not_exist", strict=True)
    with pytest.raises(ValueError):
        create_object_store("does_not_exist", strict=True)


@pytest.mark.asyncio
async def test_local_fs_blob_store_roundtrip_and_path_traversal_guard(tmp_path: Path) -> None:
    store = LocalFsBlobStore(tmp_path / "objects")
    await store.initialize()

    uri = await store.put_json_gz("replay/2026/12/31/req_123.json.gz", {"hello": "世界", "n": 42})
    assert uri == "local://replay/2026/12/31/req_123.json.gz"

    loaded = await store.get_json_gz(uri)
    assert loaded == {"hello": "世界", "n": 42}

    health = await store.health_check()
    assert health.ok is True
    assert health.stats["object_count"] == 1

    # Path traversal must be rejected
    with pytest.raises(ValueError):
        await store.put_bytes("../escape.txt", b"bad")
    assert await store.get_bytes("local://../../secret") is None

    assert await store.delete(uri) is True
    assert await store.get_json_gz(uri) is None


@pytest.mark.asyncio
async def test_s3_blob_store_sigv4_addressing_and_crud() -> None:
    bucket_data: dict[str, bytes] = {}
    seen_requests: list[tuple[str, str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        auth = request.headers.get("Authorization", "")
        seen_requests.append((request.method, str(request.url), auth))
        assert auth.startswith("AWS4-HMAC-SHA256 Credential=AKTEST/")
        assert "X-Amz-Content-Sha256" in request.headers
        assert "X-Amz-Date" in request.headers
        path = request.url.path
        if request.method == "PUT":
            bucket_data[path] = request.content
            return httpx.Response(200)
        if request.method == "GET":
            if path not in bucket_data:
                return httpx.Response(404)
            return httpx.Response(200, content=bucket_data[path])
        if request.method == "DELETE":
            bucket_data.pop(path, None)
            return httpx.Response(204)
        if request.method == "HEAD":
            return httpx.Response(200)
        return httpx.Response(405)

    # 1. MinIO / localhost auto -> path-style
    mock_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    s3_minio = S3ObjectBlobStore(
        endpoint="http://127.0.0.1:9000",
        bucket="mybucket",
        access_key="AKTEST",
        secret_key="SKTEST",
        region="us-east-1",
        prefix="og",
        addressing_style="auto",
        client=mock_client,
    )
    uri = await s3_minio.put_json_gz("replay/req_s3.json.gz", {"ok": True})
    assert uri == "s3://mybucket/og/replay/req_s3.json.gz"
    assert seen_requests[-1][1] == "http://127.0.0.1:9000/mybucket/og/replay/req_s3.json.gz"
    assert await s3_minio.get_json_gz(uri) == {"ok": True}
    health = await s3_minio.health_check()
    assert health.ok is True
    assert await s3_minio.delete(uri) is True
    assert await s3_minio.get_json_gz(uri) is None
    await mock_client.aclose()

    # 2. Aliyun OSS auto -> virtual-hosted-style
    mock_client_oss = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    s3_oss = S3ObjectBlobStore(
        endpoint="https://oss-cn-hangzhou.aliyuncs.com",
        bucket="ossbucket",
        access_key="AKTEST",
        secret_key="SKTEST",
        region="oss-cn-hangzhou",
        prefix="",
        addressing_style="auto",
        client=mock_client_oss,
    )
    uri2 = await s3_oss.put_bytes("archive/a.jsonl.gz", b"data")
    assert uri2 == "s3://ossbucket/archive/a.jsonl.gz"
    assert seen_requests[-1][1] == "https://ossbucket.oss-cn-hangzhou.aliyuncs.com/archive/a.jsonl.gz"
    await mock_client_oss.aclose()


@pytest.mark.asyncio
async def test_elasticsearch_document_store_roundtrip() -> None:
    docs: dict[str, dict[str, Any]] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers.get("Authorization") == "ApiKey test-key"
        path = request.url.path
        if request.method == "PUT" and "/_doc/" in path:
            doc_id = path.split("/_doc/", 1)[1]
            docs[doc_id] = json.loads(request.content.decode("utf-8"))
            return httpx.Response(201, json={"result": "created"})
        if request.method == "POST" and path.endswith("/_search"):
            body = json.loads(request.content.decode("utf-8"))
            q = body.get("query") or {}
            if "terms" in q:
                ids = next(iter(q["terms"].values()))
                hits = [{"_id": k, "_source": v} for k, v in docs.items() if k in ids]
            else:
                hits = [{"_id": k, "_source": v} for k, v in docs.items()]
            return httpx.Response(200, json={"hits": {"hits": hits}})
        if request.method == "POST" and path.endswith("/_delete_by_query"):
            cnt = len(docs)
            docs.clear()
            return httpx.Response(200, json={"deleted": cnt})
        if request.method == "GET" and path == "/_cluster/health":
            return httpx.Response(200, json={"cluster_name": "es-test", "status": "green"})
        return httpx.Response(404)

    client = httpx.AsyncClient(
        base_url="http://es.local:9200",
        headers={"Authorization": "ApiKey test-key"},
        transport=httpx.MockTransport(handler),
    )
    es = ElasticsearchDocumentStore("http://es.local:9200", api_key="test-key", index_prefix="og", client=client)

    ref = await es.put_audit_trace("req_es_1", {"plugin_trace": [{"plugin": "pii_guard"}], "prompt_preview": "hi"})
    assert ref.startswith("es://og-audit-traces-") and ref.endswith("/req_es_1")
    got = await es.get_audit_trace("req_es_1")
    assert got is not None and got["plugin_trace"][0]["plugin"] == "pii_guard"
    rids = await es.search_audit_request_ids(query="hi", plugin_name="pii_guard")
    assert rids == ["req_es_1"]
    h = await es.health_check()
    assert h.ok is True
    deleted = await es.delete_before(None)
    assert deleted["audit_traces"] == 1
    await client.aclose()


@pytest.mark.asyncio
async def test_mongo_document_store_with_mock_db() -> None:
    class _FakeCursor:
        def __init__(self, items: list[dict[str, Any]]) -> None:
            self._items = items

        def sort(self, *_a: Any, **_kw: Any) -> "_FakeCursor":
            return self

        def limit(self, n: int) -> "_FakeCursor":
            self._items = self._items[:n]
            return self

        def __aiter__(self):
            self._iter = iter(self._items)
            return self

        async def __anext__(self) -> dict[str, Any]:
            try:
                return next(self._iter)
            except StopIteration as exc:
                raise StopAsyncIteration from exc

    class _FakeCollection:
        def __init__(self) -> None:
            self.rows: dict[str, dict[str, Any]] = {}
            self.indexes: list[Any] = []

        async def create_index(self, field: str, **kwargs: Any) -> None:
            self.indexes.append((field, kwargs))

        async def replace_one(self, flt: dict[str, Any], doc: dict[str, Any], upsert: bool = False) -> None:
            self.rows[flt["ref_id"]] = dict(doc)

        async def find_one(self, flt: dict[str, Any]) -> dict[str, Any] | None:
            row = self.rows.get(flt["ref_id"])
            return dict(row) if row else None

        def find(self, flt: dict[str, Any], _proj: Any = None) -> _FakeCursor:
            if "ref_id" in flt and isinstance(flt["ref_id"], dict) and "$in" in flt["ref_id"]:
                ids = set(flt["ref_id"]["$in"])
                return _FakeCursor([dict(v) for k, v in self.rows.items() if k in ids])
            return _FakeCursor([dict(v) for v in self.rows.values()])

        async def delete_many(self, _flt: dict[str, Any]) -> Any:
            n = len(self.rows)
            self.rows.clear()
            return type("DelRes", (), {"deleted_count": n})()

        async def estimated_document_count(self) -> int:
            return len(self.rows)

    class _FakeDb:
        def __init__(self) -> None:
            self.cols: dict[str, _FakeCollection] = {}

        def __getitem__(self, name: str) -> _FakeCollection:
            return self.cols.setdefault(name, _FakeCollection())

        async def command(self, cmd: str) -> dict[str, Any]:
            return {"ok": 1}

    fake_db = _FakeDb()
    mongo = MongoDocumentStore("mongodb://localhost:27017", "omnigate_test", ttl_days=14, database=fake_db)
    await mongo.initialize()
    assert any(kw.get("expireAfterSeconds") == 14 * 86400 for _, kw in fake_db["audit_traces"].indexes)

    ref = await mongo.put_audit_trace("req_m1", {"plugin_trace": [{"plugin": "rate_limit"}]})
    assert ref == "mongodb://omnigate_test/audit_traces/req_m1"
    got = await mongo.get_audit_trace("req_m1")
    assert got is not None and got["plugin_trace"][0]["plugin"] == "rate_limit"
    h = await mongo.health_check()
    assert h.ok is True
    assert (await mongo.delete_before(None))["audit_traces"] == 1


@pytest.mark.asyncio
async def test_facade_fail_open_falls_back_to_inline() -> None:
    facade = LogStorageFacade(doc_store=_FailingDocStore(), blob_store=_FailingBlobStore())
    trace = [{"plugin": "billing_audit", "status": "ok"}]
    replay = json.dumps({"model": "chat-fast", "messages": [{"role": "user", "content": "hi"}]})

    refs = await facade.write_audit_artifacts(
        request_id="req_fail_open",
        plugin_trace=trace,
        replay_payload_json=replay,
    )
    # Must NOT raise, and must preserve inline fallback so no data is lost
    assert refs.trace_ref == ""
    assert json.loads(refs.inline_trace_json) == trace
    assert refs.payload_uri == ""
    assert refs.inline_payload_json == replay


# -------------------- END-TO-END GATEWAY INTEGRATION TEST --------------------


@pytest.mark.asyncio
async def test_e2e_three_tier_pluggable_log_storage_lifecycle(tmp_path: Path) -> None:
    mem_doc = _InMemoryDocStore()
    local_blob = LocalFsBlobStore(tmp_path / "e2e_objects")
    prev_capture_full = settings.omnigate_capture_full_response

    await log_storage.reconfigure(doc_store=mem_doc, blob_store=local_blob)
    settings.omnigate_capture_full_response = True
    try:
        async with app.router.lifespan_context(app):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                # 1. Login as admin (if auth is enabled)
                admin_headers: dict[str, str] = {}
                if settings.omnigate_admin_auth_enabled:
                    login_res = await client.post(
                        "/api/auth/login",
                        json={"username": settings.omnigate_admin_user, "password": settings.omnigate_admin_password},
                    )
                    assert login_res.status_code == 200
                    admin_headers = {"Authorization": f"Bearer {login_res.json()['access_token']}"}

                # 2. Verify /health exposes three-tier log storage modes
                h_res = await client.get("/health")
                assert h_res.status_code == 200
                assert h_res.json()["log_storage"]["document"] == "memdoc"
                assert h_res.json()["log_storage"]["object"] == "local"

                # 3. Create an App Key and send a chat completion
                create_key = await client.post(
                    "/api/keys",
                    headers=admin_headers,
                    json={"name": "ThreeTierApp", "budget_cny": 50.0, "model_access_mode": "all"},
                )
                assert create_key.status_code == 200
                app_id = create_key.json()["id"]
                app_key = create_key.json()["plain_key"]

                chat_res = await client.post(
                    "/v1/chat/completions",
                    headers={"Authorization": f"Bearer {app_key}"},
                    json={
                        "model": "chat-fast",
                        "messages": [{"role": "user", "content": "测试三层日志存储链路UNIQUE_MARKER_9981"}],
                    },
                )
                assert chat_res.status_code == 200

                # 4. Inspect DB row directly: inline JSON columns should be skinny, refs populated
                async with AsyncSessionLocal() as db:
                    row = (
                        await db.execute(
                            select(AuditLog)
                            .where(AuditLog.prompt_preview.contains("UNIQUE_MARKER_9981"))
                            .order_by(AuditLog.id.desc())
                            .limit(1)
                        )
                    ).scalar_one()
                    assert row.trace_ref.startswith("memdoc://audit_traces/")
                    assert row.plugin_trace_json == "[]"
                    assert row.payload_uri.startswith("local://replay/")
                    assert row.request_payload_json == ""
                    log_id = row.id
                    req_id = row.request_id

                # 5. GET /api/logs must hydrate plugin_trace from doc store & support plugin/query search
                logs_res = await client.get(
                    "/api/logs",
                    headers=admin_headers,
                    params={"q": "UNIQUE_MARKER_9981", "plugin": "billing_audit", "paginated": "true"},
                )
                assert logs_res.status_code == 200
                items = logs_res.json()["items"]
                assert any(it["request_id"] == req_id and len(it["plugin_trace"]) > 0 for it in items)

                # 6. Replay payload & optional full response must load from LocalFsBlobStore
                replay_res = await client.get(f"/api/logs/{log_id}/replay-payload", headers=admin_headers)
                assert replay_res.status_code == 200
                rdata = replay_res.json()
                assert rdata["full_captured"] is True
                assert rdata["payload_uri"].startswith("local://replay/")
                assert rdata["response_capture"] is not None
                assert len(rdata["response_capture"]["response_text"]) > 0

                # 7. Quality eval details stored externally and hydrated on GET
                q_run = await client.post(
                    "/api/quality-evals/run",
                    headers=admin_headers,
                    json={
                        "logical_model": "chat-fast",
                        "provider_name": "mock",
                        "prompt": "质检问题",
                        "response": "这是一段完整清晰的测试回复内容，用于验证文档存储分层。",
                    },
                )
                assert q_run.status_code == 200
                eval_rid = q_run.json()["request_id"]
                async with AsyncSessionLocal() as db:
                    q_row = (
                        await db.execute(select(QualityEvalRecord).where(QualityEvalRecord.request_id == eval_rid))
                    ).scalar_one()
                    assert q_row.detail_ref.startswith("memdoc://quality_eval_details/")
                    assert q_row.dimensions_json == "{}"
                q_list = await client.get("/api/quality-evals", headers=admin_headers)
                assert q_list.status_code == 200
                matched_q = next(x for x in q_list.json()["items"] if x["request_id"] == eval_rid)
                assert "completeness" in matched_q["dimensions"]
                assert matched_q["reason"]

                # 8. Batch job input & results stored in LocalFsBlobStore
                b_create = await client.post(
                    "/api/batches",
                    headers=admin_headers,
                    json={
                        "name": "BlobBatch",
                        "app_id": app_id,
                        "model_name": "chat-fast",
                        "items": [{"custom_id": "item-1", "prompt": "批处理对象存储测试"}],
                        "run_immediately": False,
                    },
                )
                assert b_create.status_code == 200
                batch_id = b_create.json()["item"]["batch_id"]
                assert b_create.json()["item"]["input_uri"].startswith("local://batches/")
                b_run = await client.post(f"/api/batches/{batch_id}/run-now", headers=admin_headers)
                assert b_run.status_code == 200
                b_item = b_run.json()["item"]
                assert b_item["results_uri"].startswith("local://batches/")
                assert len(b_item["results"]) == 1
                assert b_item["results"][0]["status"] == "ok"
                async with AsyncSessionLocal() as db:
                    bj = (await db.execute(select(BatchJob).where(BatchJob.batch_id == batch_id))).scalar_one()
                    assert bj.input_items_json == "[]"
                    assert bj.results_json == "[]"
                b_dl = await client.get(f"/api/batches/{batch_id}/results", headers=admin_headers)
                assert b_dl.status_code == 200 and "item-1" in b_dl.text
                b_del = await client.delete(f"/api/batches/{batch_id}", headers=admin_headers)
                assert b_del.status_code == 200
                assert await local_blob.get_bytes(b_item["results_uri"]) is None

                # 9. Storage info reports all three tiers
                st_res = await client.get("/api/maintenance/storage-info", headers=admin_headers)
                assert st_res.status_code == 200
                st = st_res.json()
                assert st["log_storage"]["document"]["backend"] == "memdoc"
                assert st["log_storage"]["object"]["backend"] == "local"
                assert st["capture_full_response"] is True

                # 10. Cleanup archives expired records to LocalFsBlobStore before deletion
                clean_res = await client.post(
                    "/api/maintenance/cleanup-logs",
                    headers=admin_headers,
                    json={
                        "retention_days": 0,
                        "include_admin_audit": False,
                        "optimize_db": False,
                        "archive_before_delete": True,
                    },
                )
                assert clean_res.status_code == 200
                cdata = clean_res.json()
                assert cdata["archived"] is True
                assert len(cdata["archive_uris"]) >= 1
                # Verify archive gzipped JSONL is valid and readable
                audit_archive_uri = next(u for u in cdata["archive_uris"] if "audit_logs" in u)
                raw_gz = await local_blob.get_bytes(audit_archive_uri)
                assert raw_gz is not None
                lines = [json.loads(line) for line in gzip.decompress(raw_gz).decode("utf-8").splitlines() if line.strip()]
                assert any(r["request_id"] == req_id for r in lines)
                # External doc store was also cleaned
                assert len(mem_doc.traces) == 0
    finally:
        settings.omnigate_capture_full_response = prev_capture_full
        await log_storage.reconfigure(doc_store=InlineDocumentStore(), blob_store=InlineBlobStore())


@pytest.mark.asyncio
async def test_online_log_storage_settings_hot_switch_and_encryption(tmp_path: Path) -> None:
    from sqlalchemy import delete as sa_delete
    from app.core.log_storage.facade import LOG_STORAGE_SETTING_KEY
    from app.db.models import SystemSetting

    hot_dir = str(tmp_path / "hot_objects")
    try:
        async with app.router.lifespan_context(app):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                admin_headers: dict[str, str] = {}
                if settings.omnigate_admin_auth_enabled:
                    login_res = await client.post(
                        "/api/auth/login",
                        json={"username": settings.omnigate_admin_user, "password": settings.omnigate_admin_password},
                    )
                    assert login_res.status_code == 200
                    admin_headers = {"Authorization": f"Bearer {login_res.json()['access_token']}"}

                # 1. GET initial settings
                g0 = await client.get("/api/settings/log-storage", headers=admin_headers)
                assert g0.status_code == 200
                assert g0.json()["config"]["object_store_backend"] == "inline"

                # 2. Test connection for local object store (must not mutate live inline backend)
                t_ok = await client.post(
                    "/api/settings/log-storage/test",
                    headers=admin_headers,
                    json={
                        "doc_store_backend": "inline",
                        "object_store_backend": "local",
                        "object_local_dir": hot_dir,
                    },
                )
                assert t_ok.status_code == 200
                assert t_ok.json()["ok"] is True
                assert t_ok.json()["object"]["backend"] == "local"
                assert log_storage.blob_store.backend_name == "inline"

                # 3. Test invalid s3 config without endpoint -> 400
                t_bad = await client.post(
                    "/api/settings/log-storage/test",
                    headers=admin_headers,
                    json={"doc_store_backend": "inline", "object_store_backend": "s3", "s3_endpoint": ""},
                )
                assert t_bad.status_code == 400

                # 4. Save & hot-switch to local object store + store encrypted S3/ES secrets for later
                put1 = await client.put(
                    "/api/settings/log-storage",
                    headers=admin_headers,
                    json={
                        "doc_store_backend": "inline",
                        "es_url": "https://es-a.example.com:9200",
                        "es_api_key": "SUPER_SECRET_ES_KEY_12345",
                        "object_store_backend": "local",
                        "object_local_dir": hot_dir,
                        "s3_endpoint": "https://oss-cn-hangzhou.aliyuncs.com",
                        "s3_bucket": "demo-bucket",
                        "s3_secret_key": "SUPER_SECRET_S3_KEY_98765",
                        "archive_on_cleanup": True,
                        "capture_full_response": True,
                    },
                )
                assert put1.status_code == 200
                cfg1 = put1.json()["config"]
                assert cfg1["source"] == "database"
                assert cfg1["object_store_backend"] == "local"
                assert cfg1["has_s3_secret_key"] is True
                assert cfg1["has_es_api_key"] is True
                assert "SUPER_SECRET" not in json.dumps(cfg1)

                # Verify Fernet encryption in SystemSetting (plaintext secrets must NEVER appear in DB)
                async with AsyncSessionLocal() as db:
                    row = await db.get(SystemSetting, LOG_STORAGE_SETTING_KEY)
                    assert row is not None
                    assert "SUPER_SECRET_S3_KEY_98765" not in row.value_json
                    assert "SUPER_SECRET_ES_KEY_12345" not in row.value_json

                # Live /health immediately reflects hot-switched local object store
                h1 = await client.get("/health")
                assert h1.status_code == 200
                assert h1.json()["log_storage"]["object"] == "local"

                # 5. Re-save with blank secret on same host -> preserves encrypted secret
                put2 = await client.put(
                    "/api/settings/log-storage",
                    headers=admin_headers,
                    json={
                        "doc_store_backend": "inline",
                        "es_url": "https://es-a.example.com:9200",
                        "es_api_key": "",
                        "object_store_backend": "local",
                        "object_local_dir": hot_dir,
                        "s3_endpoint": "https://oss-cn-hangzhou.aliyuncs.com",
                        "s3_bucket": "demo-bucket",
                        "s3_secret_key": "",
                        "capture_full_response": False,
                    },
                )
                assert put2.status_code == 200
                assert put2.json()["config"]["has_s3_secret_key"] is True
                assert put2.json()["config"]["has_es_api_key"] is True
                assert put2.json()["config"]["capture_full_response"] is False

                # 6. Changing S3 endpoint host with blank secret must NOT carry over old secret to new host
                put3 = await client.put(
                    "/api/settings/log-storage",
                    headers=admin_headers,
                    json={
                        "doc_store_backend": "inline",
                        "object_store_backend": "local",
                        "object_local_dir": hot_dir,
                        "s3_endpoint": "https://other-host.example.com",
                        "s3_bucket": "demo-bucket",
                        "s3_secret_key": "",
                    },
                )
                assert put3.status_code == 200
                assert put3.json()["config"]["has_s3_secret_key"] is False

                # 7. Simulate restart: reset to env defaults, then sync_from_db restores local backend
                await log_storage.reset_to_env_defaults()
                assert log_storage.blob_store.backend_name == "inline"
                async with AsyncSessionLocal() as db:
                    await log_storage.sync_from_db(db)
                assert log_storage.blob_store.backend_name == "local"
    finally:
        async with AsyncSessionLocal() as db:
            await db.execute(sa_delete(SystemSetting).where(SystemSetting.key == LOG_STORAGE_SETTING_KEY))
            await db.commit()
        await log_storage.reset_to_env_defaults()
