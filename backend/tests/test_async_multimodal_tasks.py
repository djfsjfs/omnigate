from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import time
from typing import Any

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import update

from app.config import settings
from app.core.async_protocols import (
    ASYNC_PROTOCOL_PRESETS,
    SKU_FAMILY_TEMPLATES,
    extract_async_fields,
    render_body_template,
    resolve_safe_dynamic_poll_url,
    rewrite_task_id_in_payload,
    validate_execution_config,
)
from app.core.async_task_reconciler import reconcile_due_async_tasks_once
from app.core.billing_rules import BILLING_RULE_PRESETS
from app.core.providers import (
    CustomOpenAIAdapter,
    resolve_lifecycle_url,
    safe_encode_task_id,
    validate_endpoint_override,
)
from app.db.database import AsyncSessionLocal
from app.db.models import GatewayTask, Provider
from app.main import app


@pytest.fixture()
def client():
    orig_auth = settings.omnigate_admin_auth_enabled
    settings.omnigate_admin_auth_enabled = False
    try:
        with TestClient(app) as tc:
            yield tc
    finally:
        settings.omnigate_admin_auth_enabled = orig_auth


def _get_mock_provider_id(client: TestClient) -> int:
    providers = client.get("/api/providers").json()
    mock_p = next((p for p in providers if p["adapter_type"] == "mock"), None)
    assert mock_p is not None
    return int(mock_p["id"])


def _create_app_key(client: TestClient, name: str, budget_cny: float = 50.0) -> dict[str, Any]:
    res = client.post(
        "/api/keys",
        json={"name": name, "budget_cny": budget_cny, "model_access_mode": "all"},
    )
    assert res.status_code == 200, res.text
    return res.json()


def _get_app_key_row(client: TestClient, key_id: int) -> dict[str, Any]:
    keys = client.get("/api/keys").json()
    row = next((k for k in keys if int(k["id"]) == key_id), None)
    assert row is not None
    return row


def _create_async_video_model(
    client: TestClient,
    provider_id: int,
    model_name: str,
    *,
    response_mode: str = "normalized",
    wait_mode: str = "async_only",
    sync_wait_timeout_sec: int = 10,
    min_async_reserve_cny: float = 1.0,
) -> dict[str, Any]:
    video_preset = next(p for p in BILLING_RULE_PRESETS if p["id"] == "tencent_video_res_token")
    res = client.post(
        "/api/models",
        json={
            "provider_id": provider_id,
            "model_name": model_name,
            "upstream_model": "viduq1",
            "upstream_endpoint_override": "/v1/vidu/img2video",
            "billing_mode": video_preset["billing_mode"],
            "billing_config": video_preset["billing_config"],
            "output_modalities": ["video"],
            "execution_config": {
                "execution_mode": "async",
                "protocol_preset": "tencent_tokenhub_vidu",
                "response_mode": response_mode,
                "wait_mode": wait_mode,
                "sync_wait_timeout_sec": sync_wait_timeout_sec,
                "min_async_reserve_cny": min_async_reserve_cny,
                "submit": {"method": "POST", "url": "/v1/vidu/img2video", "headers": {}},
                "poll": {"method": "GET", "url": "/v1/videos/tasks/{task_id}", "headers": {}},
                "cancel": {"method": "POST", "url": "/v1/videos/tasks/{task_id}/cancel", "headers": {}},
            },
        },
    )
    assert res.status_code == 200, res.text
    return res.json()


# ==================== 1. UNIT TESTS: PRESETS, EXTRACTORS, PASSTHROUGH & SECURITY ====================


def test_presets_extractors_passthrough_and_body_template():
    preset_ids = {p["id"] for p in ASYNC_PROTOCOL_PRESETS}
    expected_presets = {
        "tencent_tokenhub_vidu",
        "tencent_tokenhub_hunyuan",
        "dashscope_wanx_async",
        "volcengine_ark_video",
        "kling_video_async",
        "minimax_video_async",
        "openai_videos_async",
        "custom_async",
    }
    assert expected_presets.issubset(preset_ids)

    family_ids = {t["id"] for t in SKU_FAMILY_TEMPLATES}
    assert {
        "tencent_tokenhub_vidu",
        "tencent_tokenhub_hunyuan",
        "dashscope_wanx",
        "volcengine_seedance",
        "kling_video",
    }.issubset(family_ids)

    # DashScope nested extraction
    ds_res = extract_async_fields(
        {
            "output": {
                "task_id": "ds_task_9988",
                "task_status": "SUCCEEDED",
                "video_url": "https://cdn.aliyuncs.com/v.mp4",
            },
            "usage": {"video_tokens": 120000},
        },
        {"execution_mode": "async", "protocol_preset": "dashscope_wanx_async"},
        request_json={"duration": 5, "resolution": "720p"},
    )
    assert ds_res["task_id"] == "ds_task_9988"
    assert ds_res["status"] == "succeeded"
    assert ds_res["video_url"] == "https://cdn.aliyuncs.com/v.mp4"
    assert ds_res["video_tokens"] == 120000

    # Kling nested extraction + passthrough task_id rewrite
    kling_payload = {
        "code": 0,
        "data": {
            "task_id": "kling_raw_777",
            "task_status": "succeed",
            "task_result": {"videos": [{"url": "https://kling.cdn/out.mp4", "duration": "5.0"}]},
        },
    }
    kling_ext = extract_async_fields(
        kling_payload,
        {"execution_mode": "async", "protocol_preset": "kling_video_async"},
    )
    assert kling_ext["task_id"] == "kling_raw_777"
    assert kling_ext["status"] == "succeeded"
    assert kling_ext["video_url"] == "https://kling.cdn/out.mp4"

    rewritten = rewrite_task_id_in_payload(
        kling_payload,
        "og_task_abc123",
        ["response.data.task_id", "response.task_id"],
    )
    assert rewritten["data"]["task_id"] == "og_task_abc123"
    assert kling_payload["data"]["task_id"] == "kling_raw_777"  # deep copy preserved

    # Body template rendering for POST poll APIs
    rendered = render_body_template(
        {"Action": "DescribeTask", "TaskId": "{task_id}", "Meta": {"Model": "{model}"}},
        {"task_id": "up_123", "model": "viduq1"},
    )
    assert rendered == {"Action": "DescribeTask", "TaskId": "up_123", "Meta": {"Model": "viduq1"}}


def test_task_id_url_security_ssrf_and_dynamic_poll_origin_pinning():
    # Reject path traversal, separators, query/fragment/userinfo, whitespace, control chars, overlong
    bad_task_ids = [
        "",
        ".",
        "..",
        "../admin",
        "abc/def",
        "abc\\def",
        "abc?x=1",
        "abc#frag",
        "abc@evil.com",
        "%2e%2e",
        "foo%2fbar",
        "task 123",
        "task\r\nX-Evil: 1",
        "a" * 201,
    ]
    for bad in bad_task_ids:
        with pytest.raises(ValueError):
            safe_encode_task_id(bad)

    assert safe_encode_task_id("task_abc-123:v1.0") == "task_abc-123:v1.0"

    # Placeholders: {task_id} forbidden on submit, allowed on poll path/query, NEVER in host
    with pytest.raises(ValueError):
        validate_endpoint_override("/v1/tasks/{task_id}", capability="videos", allow_task_placeholders=False)
    with pytest.raises(ValueError):
        validate_endpoint_override(
            "https://{task_id}.attacker.example.com/v1/tasks",
            capability="videos",
            allow_task_placeholders=True,
        )
    assert (
        validate_endpoint_override(
            "/v1/query/video_generation?task_id={task_id}",
            capability="videos",
            allow_task_placeholders=True,
        )
        == "/v1/query/video_generation?task_id={task_id}"
    )

    # Lifecycle URL 3-shape resolution + safe encoding
    prov = Provider(
        name="tokenhub",
        adapter_type="custom_openai",
        base_url="https://api.tokenhub.example.com/v1?env=prod",
        endpoint_overrides_json="{}",
    )
    adapter = CustomOpenAIAdapter()
    assert (
        resolve_lifecycle_url(adapter, prov, "/v1/videos/tasks/{task_id}", "videos", task_id="up_999")
        == "https://api.tokenhub.example.com/v1/videos/tasks/up_999?env=prod"
    )
    assert (
        resolve_lifecycle_url(adapter, prov, "query/tasks?task_id={task_id}", "videos", task_id="up_999")
        == "https://api.tokenhub.example.com/v1/query/tasks?env=prod&task_id=up_999"
    )

    # Cross-origin poll URL in execution_config MUST be rejected
    with pytest.raises(ValueError, match="同源"):
        validate_execution_config(
            {
                "execution_mode": "async",
                "submit": {"method": "POST", "url": "/v1/vidu/img2video"},
                "poll": {"method": "GET", "url": "https://evil.example.com/v1/tasks/{task_id}"},
            },
            provider=prov,
        )

    # Dynamic cross-origin poll_url returned by upstream MUST be rejected
    with pytest.raises(ValueError, match="同一域名"):
        resolve_safe_dynamic_poll_url("https://attacker.example.com/steal-key", prov)

    # Same-origin dynamic poll_url accepted
    assert (
        resolve_safe_dynamic_poll_url("https://api.tokenhub.example.com/v1/tasks/abc123", prov)
        == "https://api.tokenhub.example.com/v1/tasks/abc123"
    )


# ==================== 2. API TEST: BATCH SKU CREATION (OPTION A) ====================


def test_batch_sku_create_vidu_family(client: TestClient):
    mock_pid = _get_mock_provider_id(client)
    ts = int(time.time() * 1000)
    prefix = f"t{ts}-"

    res = client.post(
        "/api/models/batch-sku",
        json={
            "provider_id": mock_pid,
            "family_template_id": "tencent_tokenhub_vidu",
            "model_prefix": prefix,
        },
    )
    assert res.status_code == 200, res.text
    data = res.json()
    assert data["ok"] is True
    assert data["created_count"] == 3
    assert data["skipped"] == []

    created_by_name = {m["model_name"]: m for m in data["created"]}
    expected_map = {
        f"{prefix}viduq1-img2video": "/v1/vidu/img2video",
        f"{prefix}viduq1-reference2video": "/v1/vidu/reference2video",
        f"{prefix}viduq1-start-end2video": "/v1/vidu/start-end2video",
    }
    assert set(created_by_name.keys()) == set(expected_map.keys())
    for mname, submit_url in expected_map.items():
        m = created_by_name[mname]
        assert m["upstream_model"] == "viduq1"
        assert m["execution_config"]["execution_mode"] == "async"
        assert m["execution_config"]["protocol_preset"] == "tencent_tokenhub_vidu"
        assert m["execution_config"]["submit"]["url"] == submit_url
        assert m["execution_config"]["poll"]["url"] == "/v1/videos/tasks/{task_id}"
        assert m["execution_config"]["cancel"]["url"] == "/v1/videos/tasks/{task_id}/cancel"

    # Re-running same batch skips all 3 duplicates cleanly
    res_dup = client.post(
        "/api/models/batch-sku",
        json={
            "provider_id": mock_pid,
            "family_template_id": "tencent_tokenhub_vidu",
            "model_prefix": prefix,
        },
    )
    assert res_dup.status_code == 200, res_dup.text
    assert res_dup.json()["created_count"] == 0
    assert len(res_dup.json()["skipped"]) == 3

    # Cleanup
    for m in data["created"]:
        assert client.delete(f"/api/models/{m['id']}").status_code == 200


# ==================== 3. END-TO-END ASYNC LIFECYCLE, CAS BILLING, IDOR & BUDGET ====================


def test_async_video_lifecycle_cas_billing_idor_and_budget_guard(client: TestClient):
    mock_pid = _get_mock_provider_id(client)
    ts = int(time.time() * 1000)
    mname = f"vidu-async-e2e-{ts}"
    model = _create_async_video_model(client, mock_pid, mname)
    model_id = model["id"]

    # Budget is 15.0 CNY: first submit reserves 1.25 CNY (0.05 base + 5*0.24 for 1080p before video_tokens)
    vk_a = _create_app_key(client, f"async-app-a-{ts}", budget_cny=15.0)
    vk_b = _create_app_key(client, f"async-app-b-{ts}", budget_cny=15.0)
    vk_tight = _create_app_key(client, f"async-app-tight-{ts}", budget_cny=1.0)

    # 1. Tight budget (1.0 < 1.25 reserve) MUST be blocked with 402 before creating any task
    tight_resp = client.post(
        "/v1/videos/generations",
        headers={"Authorization": f"Bearer {vk_tight['plain_key']}"},
        json={"model": mname, "prompt": "雪山延时", "resolution": "1080p", "duration": 5},
    )
    assert tight_resp.status_code == 402, tight_resp.text
    assert _get_app_key_row(client, vk_tight["id"])["reserved_cny"] == 0.0

    # 2. Submit async task with App Key A -> 202 Accepted
    sub_resp = client.post(
        "/v1/videos/generations",
        headers={"Authorization": f"Bearer {vk_a['plain_key']}"},
        json={"model": mname, "prompt": "雪山日出延时摄影", "resolution": "1080p", "duration": 5},
    )
    assert sub_resp.status_code == 202, sub_resp.text
    sub_body = sub_resp.json()
    task_id = sub_body["task_id"]
    req_id = sub_resp.headers.get("X-OmniGate-Request-Id")
    assert task_id.startswith("og_task_")
    assert sub_body["status"] == "queued"
    assert sub_body["billing_status"] == "reserved"
    assert abs(float(sub_body["reserved_cny"]) - 1.25) < 1e-4

    # Verify VirtualKey A has reserved_cny == 1.25 and used_cny == 0.0
    key_a_after_sub = _get_app_key_row(client, vk_a["id"])
    assert abs(float(key_a_after_sub["reserved_cny"]) - 1.25) < 1e-4
    assert abs(float(key_a_after_sub["used_cny"]) - 0.0) < 1e-6

    # Verify AuditLog created in async_pending phase with cost_cny == 0.0
    logs = client.get(f"/api/logs?q={req_id}&limit=5").json()
    items = logs.get("items") if isinstance(logs, dict) else logs
    matched = [x for x in items if x.get("request_id") == req_id]
    assert len(matched) == 1
    assert matched[0]["async_task_id"] == task_id
    assert matched[0]["task_phase"] == "async_pending"
    assert matched[0]["status_code"] == 202
    assert float(matched[0]["cost_cny"]) == 0.0

    # 3. IDOR check: App Key B MUST get 404 on poll & cancel of App Key A's task
    assert (
        client.get(
            f"/v1/videos/generations/{task_id}",
            headers={"Authorization": f"Bearer {vk_b['plain_key']}"},
        ).status_code
        == 404
    )
    assert (
        client.get(
            f"/v1/tasks/{task_id}",
            headers={"Authorization": f"Bearer {vk_b['plain_key']}"},
        ).status_code
        == 404
    )
    assert (
        client.delete(
            f"/v1/videos/generations/{task_id}",
            headers={"Authorization": f"Bearer {vk_b['plain_key']}"},
        ).status_code
        == 404
    )

    # 4. App Key A polls task -> transitions to succeeded, releases reserved_cny -> 0, bills exact 10.25 CNY
    poll_resp = client.get(
        f"/v1/videos/generations/{task_id}",
        headers={"Authorization": f"Bearer {vk_a['plain_key']}"},
    )
    assert poll_resp.status_code == 200, poll_resp.text
    poll_body = poll_resp.json()
    assert poll_body["status"] == "succeeded"
    assert poll_body["billing_status"] == "settled"
    assert abs(float(poll_body["final_cost_cny"]) - 10.25) < 1e-4
    assert poll_body["output"]["video_url"].endswith(f"/{task_id}.mp4")

    key_a_after_settle = _get_app_key_row(client, vk_a["id"])
    assert abs(float(key_a_after_settle["reserved_cny"]) - 0.0) < 1e-6
    assert abs(float(key_a_after_settle["used_cny"]) - 10.25) < 1e-4

    # Verify AuditLog backfilled to async_settled with cost_cny == 10.25 & status_code == 200
    logs_after = client.get(f"/api/logs?q={req_id}&limit=5").json()
    items_after = logs_after.get("items") if isinstance(logs_after, dict) else logs_after
    matched_after = [x for x in items_after if x.get("request_id") == req_id]
    assert len(matched_after) == 1
    assert matched_after[0]["task_phase"] == "async_settled"
    assert matched_after[0]["status_code"] == 200
    assert abs(float(matched_after[0]["cost_cny"]) - 10.25) < 1e-4

    # 5. Repeated polls via both endpoints return cached terminal result and NEVER double-bill
    for path in (f"/v1/videos/generations/{task_id}", f"/v1/tasks/{task_id}"):
        rep = client.get(path, headers={"Authorization": f"Bearer {vk_a['plain_key']}"})
        assert rep.status_code == 200
        assert rep.json()["status"] == "succeeded"
        assert abs(float(rep.json()["final_cost_cny"]) - 10.25) < 1e-4
    key_a_final = _get_app_key_row(client, vk_a["id"])
    assert abs(float(key_a_final["used_cny"]) - 10.25) < 1e-4
    assert abs(float(key_a_final["reserved_cny"]) - 0.0) < 1e-6

    # Cleanup
    assert client.delete(f"/api/models/{model_id}").status_code == 200
    assert client.delete(f"/api/keys/{vk_a['id']}").status_code == 200
    assert client.delete(f"/api/keys/{vk_b['id']}").status_code == 200
    assert client.delete(f"/api/keys/{vk_tight['id']}").status_code == 200


# ==================== 4. CANCEL REFUND, SYNC-OVER-ASYNC & PASSTHROUGH ====================


def test_async_cancel_refund_sync_wait_and_passthrough(client: TestClient):
    mock_pid = _get_mock_provider_id(client)
    ts = int(time.time() * 1000)

    # A) Cancel queued task refunds reserved_cny atomically
    m_norm = _create_async_video_model(client, mock_pid, f"vidu-cancel-{ts}")
    vk_cancel = _create_app_key(client, f"cancel-app-{ts}", budget_cny=50.0)

    sub = client.post(
        "/v1/videos/generations",
        headers={"Authorization": f"Bearer {vk_cancel['plain_key']}"},
        json={"model": m_norm["model_name"], "prompt": "测试取消", "resolution": "1080p", "duration": 5},
    )
    assert sub.status_code == 202, sub.text
    tid = sub.json()["task_id"]
    rid = sub.headers["X-OmniGate-Request-Id"]
    assert abs(float(_get_app_key_row(client, vk_cancel["id"])["reserved_cny"]) - 1.25) < 1e-4

    can = client.delete(
        f"/v1/videos/generations/{tid}",
        headers={"Authorization": f"Bearer {vk_cancel['plain_key']}"},
    )
    assert can.status_code == 200, can.text
    can_body = can.json()
    assert can_body["status"] == "canceled"
    assert can_body["billing_status"] == "refunded"
    assert float(can_body["final_cost_cny"]) == 0.0

    vk_after_cancel = _get_app_key_row(client, vk_cancel["id"])
    assert float(vk_after_cancel["reserved_cny"]) == 0.0
    assert float(vk_after_cancel["used_cny"]) == 0.0

    logs_c = client.get(f"/api/logs?q={rid}&limit=5").json()
    items_c = logs_c.get("items") if isinstance(logs_c, dict) else logs_c
    assert items_c[0]["task_phase"] == "async_canceled"
    assert float(items_c[0]["cost_cny"]) == 0.0

    # B) Sync-over-Async (wait=true) returns 200 OK directly with settled cost
    sync_resp = client.post(
        "/v1/videos/generations",
        headers={"Authorization": f"Bearer {vk_cancel['plain_key']}"},
        json={
            "model": m_norm["model_name"],
            "prompt": "同步等待视频生成",
            "resolution": "1080p",
            "duration": 5,
            "wait": True,
            "sync_wait_timeout": 5,
        },
    )
    assert sync_resp.status_code == 200, sync_resp.text
    sync_body = sync_resp.json()
    assert sync_body["status"] == "succeeded"
    assert sync_body["billing_status"] == "settled"
    assert abs(float(sync_body["final_cost_cny"]) - 10.25) < 1e-4
    vk_after_sync = _get_app_key_row(client, vk_cancel["id"])
    assert float(vk_after_sync["reserved_cny"]) == 0.0
    assert abs(float(vk_after_sync["used_cny"]) - 10.25) < 1e-4

    # C) Passthrough response_mode rewrites upstream task_id in-place to og_task_...
    m_pass = _create_async_video_model(
        client, mock_pid, f"vidu-passthrough-{ts}", response_mode="passthrough"
    )
    pass_sub = client.post(
        "/v1/videos/generations",
        headers={"Authorization": f"Bearer {vk_cancel['plain_key']}"},
        json={"model": m_pass["model_name"], "prompt": "原样透传测试", "resolution": "720p", "duration": 5},
    )
    assert pass_sub.status_code == 202, pass_sub.text
    pass_body = pass_sub.json()
    assert pass_body["task_id"].startswith("og_task_")
    assert "upstream_raw" not in pass_body  # raw vendor shape preserved!
    pass_tid = pass_body["task_id"]

    pass_poll = client.get(
        f"/v1/tasks/{pass_tid}",
        headers={"Authorization": f"Bearer {vk_cancel['plain_key']}"},
    )
    assert pass_poll.status_code == 200, pass_poll.text
    assert pass_poll.json()["task_id"] == pass_tid
    assert pass_poll.json()["status"] == "succeeded"

    # Cleanup
    assert client.delete(f"/api/models/{m_norm['id']}").status_code == 200
    assert client.delete(f"/api/models/{m_pass['id']}").status_code == 200
    assert client.delete(f"/api/keys/{vk_cancel['id']}").status_code == 200


# ==================== 5. ADMIN API: PRESETS, SIMULATE, ASYNC TASKS & RECONCILER ====================


def test_admin_async_protocols_simulate_tasks_reconcile_cancel_and_ttl_expiry(client: TestClient):
    mock_pid = _get_mock_provider_id(client)
    ts = int(time.time() * 1000)

    # 1. GET /api/async-protocols/presets
    p_resp = client.get("/api/async-protocols/presets")
    assert p_resp.status_code == 200, p_resp.text
    p_data = p_resp.json()
    assert len(p_data["presets"]) >= 8
    assert len(p_data["sku_families"]) >= 5

    # 2. POST /api/async-protocols/simulate
    sim_resp = client.post(
        "/api/async-protocols/simulate",
        json={
            "execution_config": {
                "execution_mode": "async",
                "protocol_preset": "dashscope_wanx_async",
                "response_mode": "passthrough",
            },
            "base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1",
            "upstream_model": "wanx2.1-t2v-turbo",
            "sample_request": {"duration": 5, "resolution": "720p"},
            "sample_submit_response": {"output": {"task_id": "ds_up_001", "task_status": "PENDING"}},
            "sample_poll_response": {
                "output": {
                    "task_id": "ds_up_001",
                    "task_status": "SUCCEEDED",
                    "video_url": "https://dashscope.oss/v.mp4",
                }
            },
        },
    )
    assert sim_resp.status_code == 200, sim_resp.text
    sim = sim_resp.json()
    assert sim["valid"] is True
    assert sim["submit_extracted"]["task_id"] == "ds_up_001"
    assert sim["submit_extracted"]["status"] == "queued"
    assert sim["poll_extracted"]["status"] == "succeeded"
    assert sim["poll_extracted"]["video_url"] == "https://dashscope.oss/v.mp4"
    assert sim["passthrough_submit_preview"]["output"]["task_id"].startswith("og_task_")
    assert sim["resolved_urls"]["poll"] == "https://dashscope.aliyuncs.com/api/v1/tasks/ds_up_001"

    # 3. Create 3 queued tasks for admin reconcile, admin cancel, and background TTL expiration
    m = _create_async_video_model(client, mock_pid, f"vidu-admin-ops-{ts}")
    vk = _create_app_key(client, f"admin-ops-app-{ts}", budget_cny=100.0)

    def _submit_one(prompt: str) -> str:
        r = client.post(
            "/v1/videos/generations",
            headers={"Authorization": f"Bearer {vk['plain_key']}"},
            json={"model": m["model_name"], "prompt": prompt, "resolution": "1080p", "duration": 5},
        )
        assert r.status_code == 202, r.text
        return r.json()["task_id"]

    t_reconcile = _submit_one("admin reconcile test")
    t_cancel = _submit_one("admin cancel test")
    t_expire = _submit_one("bg ttl expire test")

    # List /api/async-tasks
    list_res = client.get(f"/api/async-tasks?model={m['model_name']}")
    assert list_res.status_code == 200, list_res.text
    list_data = list_res.json()
    assert list_data["total"] == 3
    assert list_data["summary"]["queued"] >= 3
    assert float(list_data["summary"]["total_reserved_cny"]) >= 3.75 - 1e-4

    # Admin manual reconcile settles t_reconcile
    rec_res = client.post(f"/api/async-tasks/{t_reconcile}/reconcile")
    assert rec_res.status_code == 200, rec_res.text
    assert rec_res.json()["status"] == "succeeded"
    assert rec_res.json()["billing_status"] == "settled"
    assert abs(float(rec_res.json()["final_cost_cny"]) - 10.25) < 1e-4

    # Admin manual cancel refunds t_cancel
    can_res = client.post(f"/api/async-tasks/{t_cancel}/cancel")
    assert can_res.status_code == 200, can_res.text
    assert can_res.json()["status"] == "canceled"
    assert can_res.json()["billing_status"] == "refunded"

    # Background reconciler expires overdue t_expire and refunds reserved_cny
    async def _force_expire_and_run():
        past = datetime.now(timezone.utc) - timedelta(seconds=60)
        async with AsyncSessionLocal() as db:
            await db.execute(
                update(GatewayTask)
                .where(GatewayTask.task_id == t_expire)
                .values(expires_at=past, next_poll_at=past)
            )
            await db.commit()
        return await reconcile_due_async_tasks_once(batch_size=10)

    stats = asyncio.run(_force_expire_and_run())
    assert stats["expired"] >= 1

    # Verify final VirtualKey balance: only t_reconcile billed (10.25), reserved_cny == 0.0
    vk_final = _get_app_key_row(client, vk["id"])
    assert abs(float(vk_final["reserved_cny"]) - 0.0) < 1e-6
    assert abs(float(vk_final["used_cny"]) - 10.25) < 1e-4

    # Cleanup
    assert client.delete(f"/api/models/{m['id']}").status_code == 200
    assert client.delete(f"/api/keys/{vk['id']}").status_code == 200


def test_async_task_self_links_and_models_discovery_metadata(client: TestClient):
    mock_pid = _get_mock_provider_id(client)
    ts = int(time.time() * 1000)
    m = _create_async_video_model(client, mock_pid, f"vidu-discover-{ts}")
    vk = _create_app_key(client, f"app-discover-{ts}", budget_cny=50.0)

    # 1. GET /v1/models advertises execution_mode + endpoints for external callers
    models_res = client.get("/v1/models", headers={"Authorization": f"Bearer {vk['plain_key']}"})
    assert models_res.status_code == 200, models_res.text
    found = next((x for x in models_res.json()["data"] if x["id"] == m["model_name"]), None)
    assert found is not None
    assert found["execution_mode"] == "async"
    assert found["endpoints"] == {
        "submit": "/v1/videos/generations",
        "poll": "/v1/videos/generations/{task_id}",
        "cancel": "/v1/videos/generations/{task_id}",
    }

    # 2. POST /v1/videos/generations returns 202 with poll_url, cancel_url, Location & Retry-After
    sub_res = client.post(
        "/v1/videos/generations",
        headers={"Authorization": f"Bearer {vk['plain_key']}"},
        json={"model": m["model_name"], "prompt": "self-link check", "resolution": "720p", "duration": 5},
    )
    assert sub_res.status_code == 202, sub_res.text
    sub_json = sub_res.json()
    tid = sub_json["task_id"]
    expected_url = f"/v1/videos/generations/{tid}"
    assert sub_json["poll_url"] == expected_url
    assert sub_json["cancel_url"] == expected_url
    assert sub_res.headers.get("Location") == expected_url
    assert sub_res.headers.get("X-OmniGate-Poll-Url") == expected_url
    assert sub_res.headers.get("X-OmniGate-Cancel-Url") == expected_url
    assert int(sub_res.headers.get("Retry-After") or "0") >= 1

    # 3. Caller can directly GET resp["poll_url"] without manually assembling path
    poll_res = client.get(sub_json["poll_url"], headers={"Authorization": f"Bearer {vk['plain_key']}"})
    assert poll_res.status_code == 200, poll_res.text
    assert poll_res.json()["status"] == "succeeded"
    assert poll_res.json()["poll_url"] == expected_url

    # Cleanup
    assert client.delete(f"/api/models/{m['id']}").status_code == 200
    assert client.delete(f"/api/keys/{vk['id']}").status_code == 200
