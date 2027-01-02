from __future__ import annotations

import asyncio
import json
import time
from typing import Any
from unittest.mock import AsyncMock

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import delete

from app.config import settings
from app.core.alerts import alert_dispatcher
from app.core.security import create_admin_token, hash_password
from app.db.database import AsyncSessionLocal
from app.db.models import AdminUser, AlertWebhook, AuditLog, Role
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


def _run_async(coro: Any) -> Any:
    return asyncio.run(coro)


# ==================== R2-UE-01: EXACT STATUS_CODE FILTER ON GET /api/logs ====================


def test_logs_exact_status_code_filter_and_precedence(client: TestClient):
    ts = int(time.time() * 1000)
    prefix = f"r2_ue01_{ts}"
    model_a = f"model-a-{ts}"
    model_b = f"model-b-{ts}"
    req_ids = [
        f"{prefix}_200_a",
        f"{prefix}_429_a",
        f"{prefix}_429_b",
        f"{prefix}_502_a",
    ]

    async def _seed() -> None:
        async with AsyncSessionLocal() as db:
            db.add_all(
                [
                    AuditLog(
                        request_id=req_ids[0],
                        key_value="sk-r2-ue01-key",
                        logical_model=model_a,
                        provider_name="mock",
                        status_code=200,
                        tags="ok_tag",
                        prompt_preview=f"preview {prefix} 200",
                    ),
                    AuditLog(
                        request_id=req_ids[1],
                        key_value="sk-r2-ue01-key",
                        logical_model=model_a,
                        provider_name="mock",
                        status_code=429,
                        tags="rate_limited",
                        prompt_preview=f"preview {prefix} 429 a",
                    ),
                    AuditLog(
                        request_id=req_ids[2],
                        key_value="sk-r2-ue01-key",
                        logical_model=model_b,
                        provider_name="mock",
                        status_code=429,
                        tags="rate_limited",
                        prompt_preview=f"preview {prefix} 429 b",
                    ),
                    AuditLog(
                        request_id=req_ids[3],
                        key_value="sk-r2-ue01-key",
                        logical_model=model_a,
                        provider_name="mock",
                        status_code=502,
                        tags="upstream_err",
                        prompt_preview=f"preview {prefix} 502",
                    ),
                ]
            )
            await db.commit()

    async def _cleanup() -> None:
        async with AsyncSessionLocal() as db:
            await db.execute(delete(AuditLog).where(AuditLog.request_id.in_(req_ids)))
            await db.commit()

    _run_async(_seed())
    try:
        # 1. Exact status_code=429 returns only 429 rows (excludes 200 and 502)
        res_429 = client.get(f"/api/logs?q={prefix}&status_code=429&limit=20")
        assert res_429.status_code == 200, res_429.text
        rows_429 = res_429.json()
        assert {r["request_id"] for r in rows_429} == {req_ids[1], req_ids[2]}
        assert all(r["status_code"] == 429 for r in rows_429)

        # 2. Exact status_code=200 returns only 200 row
        res_200 = client.get(f"/api/logs?q={prefix}&status_code=200&limit=20")
        assert res_200.status_code == 200, res_200.text
        rows_200 = res_200.json()
        assert [r["request_id"] for r in rows_200] == [req_ids[0]]

        # 3. status_code takes precedence over broad status=ok|error
        res_prec = client.get(f"/api/logs?q={prefix}&status=ok&status_code=429&limit=20")
        assert res_prec.status_code == 200, res_prec.text
        rows_prec = res_prec.json()
        assert {r["request_id"] for r in rows_prec} == {req_ids[1], req_ids[2]}

        # 4. Combines cleanly with model/tag filters and pagination
        res_combo = client.get(
            f"/api/logs?q={prefix}&status_code=429&model={model_a}&tag=rate_limited&paginated=true&limit=20"
        )
        assert res_combo.status_code == 200, res_combo.text
        body_combo = res_combo.json()
        assert body_combo["total"] == 1
        assert [r["request_id"] for r in body_combo["items"]] == [req_ids[1]]

        # 5. Out-of-range status_code rejected with 422
        assert client.get(f"/api/logs?q={prefix}&status_code=99").status_code == 422
        assert client.get(f"/api/logs?q={prefix}&status_code=600").status_code == 422
    finally:
        _run_async(_cleanup())


def test_logs_status_code_respects_rbac_data_scope(client: TestClient):
    ts = int(time.time() * 1000)
    prefix = f"r2_ue01_rbac_{ts}"
    role_code = f"r2_scoped_{ts}"
    user_name = f"r2_user_{ts}"
    req_a = f"{prefix}_app_a_429"
    req_b = f"{prefix}_app_b_429"

    app_a = client.post(
        "/api/keys",
        json={"name": f"r2-app-a-{ts}", "budget_cny": 10.0, "model_access_mode": "all"},
    ).json()
    app_b = client.post(
        "/api/keys",
        json={"name": f"r2-app-b-{ts}", "budget_cny": 10.0, "model_access_mode": "all"},
    ).json()

    async def _seed_rbac() -> None:
        async with AsyncSessionLocal() as db:
            role = Role(
                code=role_code,
                name="R2 Scoped Log Reader",
                data_scope="own",
                permissions_json=json.dumps(["logs:read"]),
            )
            user = AdminUser(
                username=user_name,
                display_name="R2 Scoped User",
                password_hash=hash_password("TempPass123!"),
                role=role_code,
                allowed_app_ids_json=json.dumps([app_a["id"]]),
                active=True,
                token_version=1,
            )
            db.add_all(
                [
                    role,
                    user,
                    AuditLog(
                        request_id=req_a,
                        key_value=app_a["key_masked"],
                        logical_model="mock-gpt-4o",
                        provider_name="mock",
                        status_code=429,
                        prompt_preview=f"{prefix} app A",
                    ),
                    AuditLog(
                        request_id=req_b,
                        key_value=app_b["key_masked"],
                        logical_model="mock-gpt-4o",
                        provider_name="mock",
                        status_code=429,
                        prompt_preview=f"{prefix} app B",
                    ),
                ]
            )
            await db.commit()

    async def _cleanup_rbac() -> None:
        async with AsyncSessionLocal() as db:
            await db.execute(delete(AuditLog).where(AuditLog.request_id.in_([req_a, req_b])))
            await db.execute(delete(AdminUser).where(AdminUser.username == user_name))
            await db.execute(delete(Role).where(Role.code == role_code))
            await db.commit()

    _run_async(_seed_rbac())
    orig_auth = settings.omnigate_admin_auth_enabled
    try:
        settings.omnigate_admin_auth_enabled = True
        token, _ = create_admin_token(user_name, role=role_code, token_version=1)
        res = client.get(
            f"/api/logs?q={prefix}&status_code=429&limit=20",
            headers={"Authorization": f"Bearer {token}"},
        )
        assert res.status_code == 200, res.text
        rows = res.json()
        assert [r["request_id"] for r in rows] == [req_a]
    finally:
        settings.omnigate_admin_auth_enabled = orig_auth
        client.delete(f"/api/keys/{app_a['id']}")
        client.delete(f"/api/keys/{app_b['id']}")
        _run_async(_cleanup_rbac())


# ==================== R2-UE-02: LATENCY_MS ON POST /api/alerts/{id}/test ====================


def test_alert_test_returns_latency_ms(client: TestClient, monkeypatch: pytest.MonkeyPatch):
    ts = int(time.time() * 1000)
    alert_id: int | None = None

    async def _create_alert() -> int:
        async with AsyncSessionLocal() as db:
            hook = AlertWebhook(
                name=f"r2-ue02-hook-{ts}",
                channel_type="generic",
                webhook_url="https://example.invalid/webhook",
                enabled=True,
            )
            db.add(hook)
            await db.commit()
            await db.refresh(hook)
            return int(hook.id)

    async def _cleanup_alert(aid: int) -> None:
        async with AsyncSessionLocal() as db:
            await db.execute(delete(AlertWebhook).where(AlertWebhook.id == aid))
            await db.commit()

    alert_id = _run_async(_create_alert())
    try:
        async def _fake_send_ok(*args: Any, **kwargs: Any) -> tuple[bool, str]:
            await asyncio.sleep(0.02)
            return True, "推送成功（HTTP 200）"

        mock_send_ok = AsyncMock(side_effect=_fake_send_ok)
        monkeypatch.setattr(alert_dispatcher, "send_single", mock_send_ok)

        res_ok = client.post(f"/api/alerts/{alert_id}/test")
        assert res_ok.status_code == 200, res_ok.text
        data_ok = res_ok.json()
        assert data_ok["ok"] is True
        assert data_ok["detail"] == "推送成功（HTTP 200）"
        assert "latency_ms" in data_ok
        assert isinstance(data_ok["latency_ms"], int)
        assert data_ok["latency_ms"] >= 10
        assert mock_send_ok.await_count == 1

        # Failure path still returns non-negative int latency_ms
        mock_send_fail = AsyncMock(return_value=(False, "HTTP 500: upstream error"))
        monkeypatch.setattr(alert_dispatcher, "send_single", mock_send_fail)

        res_fail = client.post(f"/api/alerts/{alert_id}/test")
        assert res_fail.status_code == 200, res_fail.text
        data_fail = res_fail.json()
        assert data_fail["ok"] is False
        assert data_fail["detail"] == "HTTP 500: upstream error"
        assert isinstance(data_fail["latency_ms"], int)
        assert data_fail["latency_ms"] >= 0
        assert mock_send_fail.await_count == 1
    finally:
        if alert_id is not None:
            _run_async(_cleanup_alert(alert_id))
