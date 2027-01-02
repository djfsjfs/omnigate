from __future__ import annotations

import time
from typing import Any

from fastapi.testclient import TestClient
import pytest

from app.config import settings
from app.core.async_protocols import ASYNC_PROTOCOL_PRESETS, list_async_protocol_presets
from app.core.billing_rules import BILLING_RULE_PRESETS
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


def _create_app_key(client: TestClient, name: str, budget_cny: float = 100.0) -> dict[str, Any]:
    res = client.post(
        "/api/keys",
        json={"name": name, "budget_cny": budget_cny, "model_access_mode": "all"},
    )
    assert res.status_code == 200, res.text
    return res.json()


def _create_async_video_model(client: TestClient, provider_id: int, model_name: str) -> dict[str, Any]:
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
                "response_mode": "normalized",
                "wait_mode": "async_only",
                "min_async_reserve_cny": 1.0,
                "submit": {"method": "POST", "url": "/v1/vidu/img2video", "headers": {}},
                "poll": {"method": "GET", "url": "/v1/videos/tasks/{task_id}", "headers": {}},
                "cancel": {"method": "POST", "url": "/v1/videos/tasks/{task_id}/cancel", "headers": {}},
            },
        },
    )
    assert res.status_code == 200, res.text
    return res.json()


# ==================== UE-01 & UE-10: HTTP 202 LOGS/STATS + ASYNC_TASK_ID SEARCH + TASK_PHASE FILTER ====================


def test_logs_and_stats_treat_http_202_as_ok_and_support_async_search_and_phase(client: TestClient):
    mock_pid = _get_mock_provider_id(client)
    ts = int(time.time() * 1000)
    mname = f"ue-r2-vidu-{ts}"
    model = _create_async_video_model(client, mock_pid, mname)
    vk = _create_app_key(client, f"ue-r2-app-{ts}", budget_cny=100.0)

    try:
        stats_before = client.get("/api/stats").json()
        total_before = int(stats_before["total_requests"])
        ok_before = int(stats_before["ok_requests"])
        err_202_before = next(
            (int(e["count"]) for e in stats_before.get("error_breakdown", []) if int(e["status_code"]) == 202),
            0,
        )

        # Submit an async video task -> HTTP 202 Accepted (do NOT poll yet so AuditLog stays 202)
        sub = client.post(
            "/v1/videos/generations",
            headers={"Authorization": f"Bearer {vk['plain_key']}"},
            json={"model": mname, "prompt": "UE-01 HTTP 202 语义验证", "resolution": "1080p", "duration": 5},
        )
        assert sub.status_code == 202, sub.text
        task_id = sub.json()["task_id"]
        assert task_id.startswith("og_task_")

        # 1. Searching q=og_task_... directly finds the 202 audit log
        q_logs = client.get(f"/api/logs?q={task_id}&limit=10").json()
        assert len(q_logs) == 1
        assert q_logs[0]["async_task_id"] == task_id
        assert q_logs[0]["status_code"] == 202

        # 2. status=ok INCLUDES HTTP 202; status=error EXCLUDES HTTP 202
        ok_logs = client.get(f"/api/logs?q={task_id}&status=ok&limit=10").json()
        assert len(ok_logs) == 1
        assert ok_logs[0]["async_task_id"] == task_id

        err_logs = client.get(f"/api/logs?q={task_id}&status=error&limit=10").json()
        assert err_logs == []

        # 3. task_phase=async includes it; task_phase=sync excludes it
        async_logs = client.get(f"/api/logs?q={task_id}&task_phase=async&limit=10").json()
        assert len(async_logs) == 1
        assert async_logs[0]["async_task_id"] == task_id

        sync_logs = client.get(f"/api/logs?q={task_id}&task_phase=sync&limit=10").json()
        assert sync_logs == []

        # 4. GET /api/stats counts HTTP 202 in ok_requests & success_rate (NOT in error_breakdown)
        stats_after = client.get("/api/stats").json()
        assert int(stats_after["total_requests"]) == total_before + 1
        assert int(stats_after["ok_requests"]) == ok_before + 1
        err_202_after = next(
            (int(e["count"]) for e in stats_after.get("error_breakdown", []) if int(e["status_code"]) == 202),
            0,
        )
        assert err_202_after == err_202_before == 0
    finally:
        client.delete(f"/api/models/{model['id']}")
        client.delete(f"/api/keys/{vk['id']}")


# ==================== UE-02: BATCH RECONCILE ACTIVE ASYNC TASKS ====================


def test_batch_reconcile_active_async_tasks_endpoint(client: TestClient):
    mock_pid = _get_mock_provider_id(client)
    ts = int(time.time() * 1000)
    mname = f"ue-r2-batch-rec-{ts}"
    model = _create_async_video_model(client, mock_pid, mname)
    vk = _create_app_key(client, f"ue-r2-batch-app-{ts}", budget_cny=100.0)

    try:
        # Submit 2 queued async tasks on mock provider
        task_ids: list[str] = []
        for idx in range(2):
            sub = client.post(
                "/v1/videos/generations",
                headers={"Authorization": f"Bearer {vk['plain_key']}"},
                json={"model": mname, "prompt": f"批量对账测试 #{idx}", "resolution": "720p", "duration": 5},
            )
            assert sub.status_code == 202, sub.text
            task_ids.append(sub.json()["task_id"])

        # Call static POST /api/async-tasks/reconcile-active
        rec = client.post("/api/async-tasks/reconcile-active")
        assert rec.status_code == 200, rec.text
        data = rec.json()
        assert data["ok"] is True
        assert data["reconciled"] >= 2
        assert data["settled"] >= 2
        assert data["still_active"] == 0
        assert data["failed_errors"] == []

        # Verify both tasks are now succeeded & settled
        listed = client.get(f"/api/async-tasks?model={mname}&limit=10").json()
        by_tid = {item["task_id"]: item for item in listed["items"]}
        for tid in task_ids:
            assert tid in by_tid
            assert by_tid[tid]["status"] == "succeeded"
            assert by_tid[tid]["billing_status"] == "settled"
    finally:
        client.delete(f"/api/models/{model['id']}")
        client.delete(f"/api/keys/{vk['id']}")


# ==================== UE-07: VENDOR-ACCURATE DRY-RUN SAMPLES IN PROTOCOL PRESETS ====================


def test_async_protocol_presets_include_vendor_accurate_samples_and_simulate_succeeds(client: TestClient):
    expected_preset_ids = {
        "tencent_tokenhub_vidu",
        "tencent_tokenhub_hunyuan",
        "dashscope_wanx_async",
        "volcengine_ark_video",
        "kling_video_async",
        "minimax_video_async",
        "openai_videos_async",
        "custom_async",
    }

    # Direct helper check
    direct_presets = list_async_protocol_presets()
    assert expected_preset_ids.issubset({p["id"] for p in direct_presets})
    assert len(direct_presets) == len(ASYNC_PROTOCOL_PRESETS)

    # API check
    resp = client.get("/api/async-protocols/presets")
    assert resp.status_code == 200, resp.text
    presets = resp.json()["presets"]
    assert expected_preset_ids.issubset({p["id"] for p in presets})

    for preset in presets:
        pid = preset["id"]
        sub_sample = preset.get("sample_submit_response")
        poll_sample = preset.get("sample_poll_response")
        assert isinstance(sub_sample, dict) and sub_sample, f"{pid} missing sample_submit_response"
        assert isinstance(poll_sample, dict) and poll_sample, f"{pid} missing sample_poll_response"

        sim_resp = client.post(
            "/api/async-protocols/simulate",
            json={
                "execution_config": preset["execution_config"],
                "base_url": "https://api.example.com/v1",
                "upstream_model": "demo-video-model",
                "sample_request": {"duration": 5, "resolution": "720p"},
                "sample_submit_response": sub_sample,
                "sample_poll_response": poll_sample,
            },
        )
        assert sim_resp.status_code == 200, f"{pid} simulate failed: {sim_resp.text}"
        sim = sim_resp.json()
        assert sim["valid"] is True, f"{pid} simulate invalid"
        assert sim["submit_extracted"]["task_id"], f"{pid} failed to extract submit task_id"
        assert sim["poll_extracted"]["task_id"] == sim["submit_extracted"]["task_id"], (
            f"{pid} poll task_id mismatch"
        )
        assert sim["poll_extracted"]["status"] == "succeeded", (
            f"{pid} poll status was {sim['poll_extracted']['status']!r}, expected 'succeeded'"
        )
        assert (
            sim["poll_extracted"]["video_url"] or sim["poll_extracted"]["file_id"]
        ), f"{pid} poll sample must extract video_url or file_id"
