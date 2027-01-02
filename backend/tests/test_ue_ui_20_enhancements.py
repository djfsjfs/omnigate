from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import uuid

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import delete

from app.api.proxy import _extract_extra_params
from app.config import settings
from app.core.billing_rules import (
    BILLING_RULE_PRESETS,
    extract_billing_metrics,
    extract_billing_metrics_with_sources,
)
from app.db.database import AsyncSessionLocal
from app.db.models import AdminAuditLog, AuditLog, QualityEvalRecord, ShadowCompareRecord
from app.main import app
from app.schemas.api_schemas import PlaygroundChatRequest


@pytest.fixture()
def client():
    orig_auth = settings.omnigate_admin_auth_enabled
    settings.omnigate_admin_auth_enabled = False
    try:
        with TestClient(app) as tc:
            yield tc
    finally:
        settings.omnigate_admin_auth_enabled = orig_auth


def test_ue01_extract_billing_metrics_with_sources_and_simulate(client: TestClient):
    extractors = {
        "resolution": ["response.video_meta.resolution|lower", "request.resolution|lower", "720p"],
        "duration_sec": ["response.duration|float", "request.duration|float", 5.0],
        "image_count": ["response.data|len", 1],
    }

    # 1) Path hit + fallback + default
    metrics, sources = extract_billing_metrics_with_sources(
        extractors,
        {
            "request": {"duration": "8"},
            "response": {"video_meta": {"resolution": "1080P"}},
            "ws": {},
            "ctx": {},
        },
    )
    assert metrics["resolution"] == "1080p"
    assert sources["resolution"] == "response.video_meta.resolution|lower"
    assert metrics["duration_sec"] == 8.0
    assert sources["duration_sec"] == "request.duration|float"
    assert metrics["image_count"] == 1
    assert sources["image_count"] == "default"

    # Backward compatibility: extract_billing_metrics still returns plain dict
    plain = extract_billing_metrics(extractors, {"request": {}, "response": {}, "ws": {}, "ctx": {}})
    assert isinstance(plain, dict)
    assert plain["resolution"] == "720p"

    # 2) Simulate API returns presets + extracted_sources
    plug_res = client.get("/api/billing-rules/plugins")
    assert plug_res.status_code == 200
    assert len(plug_res.json()["presets"]) == len(BILLING_RULE_PRESETS)

    preset = next(p for p in BILLING_RULE_PRESETS if p["billing_mode"] == "tiered_matrix")
    sim_res = client.post(
        "/api/billing-rules/simulate",
        json={
            "billing_mode": preset["billing_mode"],
            "billing_config": preset["billing_config"],
            "request": preset["sample_input"].get("request", {}),
            "response": preset["sample_input"].get("response", {}),
            "ws": preset["sample_input"].get("ws", {}),
            "ctx": preset["sample_input"].get("ctx", {}),
        },
    )
    assert sim_res.status_code == 200, sim_res.text
    body = sim_res.json()
    assert body["ok"] is True
    assert isinstance(body["extracted_sources"], dict)
    assert body["extracted_sources"]


def test_ue03_cleanup_preview_dry_run_and_validation(client: TestClient):
    now = datetime.now(timezone.utc)
    tag_marker = f"ue03_{uuid.uuid4().hex[:8]}"

    async def _seed_and_cleanup_rows(seed: bool) -> list[int]:
        async with AsyncSessionLocal() as db:
            if seed:
                old_audit = AuditLog(
                    request_id=f"req_old_{tag_marker}",
                    key_value="sk-omni-••••0001",
                    logical_model="chat-smart",
                    provider_name="mock",
                    status_code=200,
                    tags=tag_marker,
                    created_at=now - timedelta(days=90),
                )
                new_audit = AuditLog(
                    request_id=f"req_new_{tag_marker}",
                    key_value="sk-omni-••••0001",
                    logical_model="chat-smart",
                    provider_name="mock",
                    status_code=200,
                    tags=tag_marker,
                    created_at=now - timedelta(days=2),
                )
                old_admin = AdminAuditLog(
                    actor_username="tester",
                    actor_role="super_admin",
                    action="test.old",
                    resource_type="config",
                    resource_name=tag_marker,
                    created_at=now - timedelta(days=90),
                )
                old_qe = QualityEvalRecord(
                    request_id=f"qe_old_{tag_marker}",
                    logical_model="chat-smart",
                    provider_name="mock",
                    score=4.5,
                    created_at=now - timedelta(days=90),
                )
                old_sc = ShadowCompareRecord(
                    primary_request_id=f"sc_old_{tag_marker}",
                    primary_model="chat-smart",
                    shadow_model="chat-fast",
                    created_at=now - timedelta(days=90),
                )
                db.add_all([old_audit, new_audit, old_admin, old_qe, old_sc])
                await db.commit()
                return [old_audit.id, new_audit.id]
            else:
                await db.execute(delete(AuditLog).where(AuditLog.tags == tag_marker))
                await db.execute(delete(AdminAuditLog).where(AdminAuditLog.resource_name == tag_marker))
                await db.execute(delete(QualityEvalRecord).where(QualityEvalRecord.request_id == f"qe_old_{tag_marker}"))
                await db.execute(delete(ShadowCompareRecord).where(ShadowCompareRecord.primary_request_id == f"sc_old_{tag_marker}"))
                await db.commit()
                return []

    asyncio.run(_seed_and_cleanup_rows(True))
    try:
        r30 = client.get("/api/maintenance/cleanup-preview?retention_days=30&include_admin_audit=false")
        assert r30.status_code == 200, r30.text
        d30 = r30.json()
        assert d30["retention_days"] == 30
        assert d30["clear_all"] is False
        assert d30["audit_logs_count"] >= 1
        assert d30["admin_audit_logs_count"] == 0
        assert d30["quality_eval_count"] >= 1
        assert d30["shadow_compare_count"] >= 1
        assert d30["total_records_count"] == (
            d30["audit_logs_count"]
            + d30["admin_audit_logs_count"]
            + d30["quality_eval_count"]
            + d30["shadow_compare_count"]
        )

        r30_admin = client.get("/api/maintenance/cleanup-preview?retention_days=30&include_admin_audit=true")
        assert r30_admin.status_code == 200
        assert r30_admin.json()["admin_audit_logs_count"] >= 1

        r0 = client.get("/api/maintenance/cleanup-preview?retention_days=0&include_admin_audit=true")
        assert r0.status_code == 200
        assert r0.json()["clear_all"] is True
        assert r0.json()["audit_logs_count"] > d30["audit_logs_count"]

        # Validation bounds
        assert client.get("/api/maintenance/cleanup-preview?retention_days=-1").status_code == 422
        assert client.get("/api/maintenance/cleanup-preview?retention_days=9999").status_code == 422
    finally:
        asyncio.run(_seed_and_cleanup_rows(False))


def test_ue04_replay_payload_billing_breakdown_recorded_and_synthesized(client: TestClient):
    # 1) Real call -> recorded billing_breakdown and clean replay payload without envelope leakage
    keys = client.get("/api/keys").json()
    app_id = keys[0]["id"]
    models = client.get("/api/models").json()
    model_name = next((m["model_name"] for m in models if m.get("routable")), models[0]["model_name"])

    res = client.post(
        "/api/playground/chat",
        json={
            "app_id": app_id,
            "model": model_name,
            "messages": [{"role": "user", "content": "测试计费拆解"}],
            "stream": False,
        },
    )
    assert res.status_code == 200, res.text
    req_id = res.json()["request_id"]
    logs = client.get(f"/api/logs?q={req_id}").json()
    assert logs
    log_id = logs[0]["id"]

    rp = client.get(f"/api/logs/{log_id}/replay-payload")
    assert rp.status_code == 200, rp.text
    rp_data = rp.json()
    assert "billing_breakdown" in rp_data
    assert isinstance(rp_data["billing_breakdown"], dict)
    assert rp_data["billing_breakdown"]["source"] in {"recorded", "synthesized"}
    assert "billing_breakdown" not in rp_data["payload"]
    assert "response_capture" not in rp_data["payload"]

    # 2) Legacy empty-payload row -> synthesized fallback with full_captured=False
    legacy_rid = f"req_legacy_{uuid.uuid4().hex[:8]}"

    async def _insert_legacy() -> int:
        async with AsyncSessionLocal() as db:
            row = AuditLog(
                request_id=legacy_rid,
                key_value="sk-omni-••••9999",
                logical_model="legacy-image-model",
                provider_name="mock",
                status_code=200,
                tags="images,billing:per_image",
                cost_cny=0.28,
                prompt_preview="draw a cat",
                request_payload_json="",
            )
            db.add(row)
            await db.commit()
            await db.refresh(row)
            return row.id

    async def _delete_legacy(lid: int) -> None:
        async with AsyncSessionLocal() as db:
            await db.execute(delete(AuditLog).where(AuditLog.id == lid))
            await db.commit()

    legacy_id = asyncio.run(_insert_legacy())
    try:
        rp_legacy = client.get(f"/api/logs/{legacy_id}/replay-payload")
        assert rp_legacy.status_code == 200
        d = rp_legacy.json()
        assert d["full_captured"] is False
        assert d["billing_breakdown"]["source"] == "synthesized"
        assert d["billing_breakdown"]["billing_mode"] == "per_image"
        assert d["billing_breakdown"]["cost_cny"] == pytest.approx(0.28)
    finally:
        asyncio.run(_delete_legacy(legacy_id))


def test_ue06_logs_hours_filter(client: TestClient):
    now = datetime.now(timezone.utc)
    marker = f"ue06_{uuid.uuid4().hex[:8]}"

    async def _manage_rows(seed: bool) -> None:
        async with AsyncSessionLocal() as db:
            if seed:
                db.add_all(
                    [
                        AuditLog(
                            request_id=f"req_old_{marker}",
                            key_value="sk-omni-••••1111",
                            logical_model=marker,
                            provider_name="mock",
                            status_code=200,
                            created_at=now - timedelta(hours=36),
                        ),
                        AuditLog(
                            request_id=f"req_recent_{marker}",
                            key_value="sk-omni-••••1111",
                            logical_model=marker,
                            provider_name="mock",
                            status_code=200,
                            created_at=now - timedelta(hours=2),
                        ),
                    ]
                )
                await db.commit()
            else:
                await db.execute(delete(AuditLog).where(AuditLog.logical_model == marker))
                await db.commit()

    asyncio.run(_manage_rows(True))
    try:
        r24 = client.get(f"/api/logs?model={marker}&hours=24&paginated=true")
        assert r24.status_code == 200
        d24 = r24.json()
        assert d24["total"] == 1
        assert d24["items"][0]["request_id"] == f"req_recent_{marker}"

        r48 = client.get(f"/api/logs?model={marker}&hours=48&paginated=true")
        assert r48.status_code == 200
        assert r48.json()["total"] == 2

        assert client.get("/api/logs?hours=0").status_code == 422
        assert client.get("/api/logs?hours=721").status_code == 422
    finally:
        asyncio.run(_manage_rows(False))


def test_ue07_playground_governance_headers_and_no_upstream_leak(client: TestClient):
    # 1) Unit check: gateway-only attribution fields NEVER leak into upstream extra_params
    req_obj = PlaygroundChatRequest(
        model="chat-smart",
        prompt="hi",
        caller_user="emp_999",
        cost_tags=["project:crm", "env:test"],
        caller_trace_id="trace_abc_123",
    )
    extra = _extract_extra_params(req_obj)
    assert "caller_user" not in extra
    assert "cost_tags" not in extra
    assert "caller_trace_id" not in extra

    # 2) Non-stream playground call persists caller_user, cost_tags, caller_trace_id to AuditLog
    keys = client.get("/api/keys").json()
    app_id = keys[0]["id"]
    models = client.get("/api/models").json()
    model_name = next((m["model_name"] for m in models if m.get("routable")), models[0]["model_name"])
    trace_id = f"trace_{uuid.uuid4().hex[:8]}"

    res = client.post(
        "/api/playground/chat",
        json={
            "app_id": app_id,
            "model": model_name,
            "messages": [{"role": "user", "content": "测试治理请求头归因"}],
            "stream": False,
            "caller_user": "emp_pg_01",
            "cost_tags": "project:crm, env:qa, project:crm",
            "caller_trace_id": trace_id,
        },
    )
    assert res.status_code == 200, res.text
    rid = res.json()["request_id"]
    rows = client.get(f"/api/logs?q={rid}").json()
    assert rows
    row = rows[0]
    assert row["caller_user"] == "emp_pg_01"
    assert row["caller_trace_id"] == trace_id
    assert row["cost_tags"] == ["project:crm", "env:qa"]

    # 3) Stream playground call also persists attribution fields
    stream_trace = f"trace_sse_{uuid.uuid4().hex[:8]}"
    s_res = client.post(
        "/api/playground/stream",
        json={
            "app_id": app_id,
            "model": model_name,
            "messages": [{"role": "user", "content": "测试流式治理请求头"}],
            "stream": True,
            "caller_user": "emp_pg_02",
            "cost_tags": ["project:sse", "env:staging"],
            "caller_trace_id": stream_trace,
        },
    )
    assert s_res.status_code == 200, s_res.text
    s_rows = client.get(f"/api/logs?q={stream_trace}").json()
    assert s_rows
    assert s_rows[0]["caller_user"] == "emp_pg_02"
    assert s_rows[0]["cost_tags"] == ["project:sse", "env:staging"]
