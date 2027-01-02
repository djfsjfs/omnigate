from __future__ import annotations

import asyncio
import csv
from datetime import datetime, timedelta, timezone
import io
import json
import time
from typing import Any

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import delete

from app.config import settings
from app.core.security import create_admin_token, hash_password
from app.db.database import AsyncSessionLocal
from app.db.models import AdminAuditLog, AdminUser, AuditLog, Role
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


def _parse_bom_csv(raw_bytes: bytes) -> list[list[str]]:
    assert raw_bytes.startswith(b"\xef\xbb\xbf"), "Expected UTF-8 BOM in CSV response"
    text = raw_bytes.decode("utf-8-sig")
    return list(csv.reader(io.StringIO(text)))


# ==================== R5-UE-02: FILTERED AUDIT LOGS EXPORT ====================


def test_logs_export_csv_and_json_filters_truncation_and_csv_injection(client: TestClient):
    ts = int(time.time() * 1000)
    prefix = f"r5_ue02_{ts}"
    model_a = f"r5-model-a-{ts}"
    model_b = f"r5-model-b-{ts}"
    now = datetime.now(timezone.utc)

    req_1 = f"{prefix}_sync_200_a"
    req_2 = f"{prefix}_sync_429_a"
    req_3 = f"{prefix}_async_202_a"
    req_4 = f"{prefix}_sync_429_b_old"
    all_rids = [req_1, req_2, req_3, req_4]

    async def _seed() -> None:
        async with AsyncSessionLocal() as db:
            db.add_all(
                [
                    AuditLog(
                        request_id=req_1,
                        key_value="og-key-r5-1",
                        logical_model=model_a,
                        provider_name="mock",
                        status_code=200,
                        tags="cache",
                        department="@SUM(A1:A2)",
                        caller_user="+1+1",
                        prompt_preview=f"=CMD|' /C calc'!A0 {prefix}",
                        async_task_id="",
                        task_phase="sync",
                        created_at=now - timedelta(minutes=10),
                    ),
                    AuditLog(
                        request_id=req_2,
                        key_value="og-key-r5-2",
                        logical_model=model_a,
                        provider_name="mock",
                        status_code=429,
                        tags="rate_limited",
                        department="-danger",
                        caller_user="alice",
                        prompt_preview=f"{prefix} rate limit hit",
                        async_task_id="",
                        task_phase="sync",
                        created_at=now - timedelta(minutes=5),
                    ),
                    AuditLog(
                        request_id=req_3,
                        key_value="og-key-r5-3",
                        logical_model=model_a,
                        provider_name="mock",
                        status_code=202,
                        tags="async",
                        department="media",
                        caller_user="bob",
                        prompt_preview=f"{prefix} video gen",
                        async_task_id=f"task_{ts}",
                        task_phase="async_pending",
                        created_at=now - timedelta(minutes=2),
                    ),
                    AuditLog(
                        request_id=req_4,
                        key_value="og-key-r5-4",
                        logical_model=model_b,
                        provider_name="mock",
                        status_code=429,
                        tags="rate_limited",
                        department="legacy",
                        caller_user="carol",
                        prompt_preview=f"{prefix} old 429",
                        async_task_id="",
                        task_phase="sync",
                        created_at=now - timedelta(hours=72),
                    ),
                ]
            )
            await db.commit()

    async def _cleanup() -> None:
        async with AsyncSessionLocal() as db:
            await db.execute(delete(AuditLog).where(AuditLog.request_id.in_(all_rids)))
            await db.commit()

    _run_async(_seed())
    try:
        # 1. CSV export with q filter -> returns all 4 rows, BOM present, formula injection neutralized
        res_csv = client.get("/api/logs/export", params={"format": "csv", "q": prefix})
        assert res_csv.status_code == 200, res_csv.text
        assert res_csv.headers["content-type"].startswith("text/csv")
        assert 'filename="omnigate-audit-logs.csv"' in res_csv.headers["content-disposition"]
        assert res_csv.headers["x-omnigate-truncated"] == "false"

        csv_rows = _parse_bom_csv(res_csv.content)
        header = csv_rows[0]
        data_rows = csv_rows[1:]
        assert len(data_rows) == 4
        rid_idx = header.index("Request ID")
        dept_idx = header.index("部门(成本中心)")
        caller_idx = header.index("调用用户")
        prompt_idx = header.index("Prompt 摘要")
        by_rid = {row[rid_idx]: row for row in data_rows}
        assert set(by_rid.keys()) == set(all_rids)

        # Verify CSV formula-injection neutralization (=, +, -, @ prefixed with ')
        assert by_rid[req_1][prompt_idx].startswith("'=CMD|")
        assert by_rid[req_1][dept_idx] == "'@SUM(A1:A2)"
        assert by_rid[req_1][caller_idx] == "'+1+1"
        assert by_rid[req_2][dept_idx] == "'-danger"

        # 2. JSON export with combined filters: status_code=429 + model=model_a
        res_json_429 = client.get(
            "/api/logs/export",
            params={"format": "json", "q": prefix, "status_code": 429, "model": model_a},
        )
        assert res_json_429.status_code == 200, res_json_429.text
        assert 'filename="omnigate-audit-logs.json"' in res_json_429.headers["content-disposition"]
        assert res_json_429.headers["x-omnigate-truncated"] == "false"
        json_items = res_json_429.json()
        assert [item["request_id"] for item in json_items] == [req_2]

        # 3. task_phase filter: async vs sync
        res_async = client.get(
            "/api/logs/export",
            params={"format": "json", "q": prefix, "task_phase": "async"},
        )
        assert res_async.status_code == 200, res_async.text
        assert [item["request_id"] for item in res_async.json()] == [req_3]

        res_sync = client.get(
            "/api/logs/export",
            params={"format": "json", "q": prefix, "task_phase": "sync", "hours": 24},
        )
        assert res_sync.status_code == 200, res_sync.text
        assert [item["request_id"] for item in res_sync.json()] == [req_2, req_1]

        # 4. Truncation detection via max_rows
        res_trunc_csv = client.get(
            "/api/logs/export",
            params={"format": "csv", "q": prefix, "max_rows": 2},
        )
        assert res_trunc_csv.status_code == 200, res_trunc_csv.text
        assert res_trunc_csv.headers["x-omnigate-truncated"] == "true"
        trunc_csv_rows = _parse_bom_csv(res_trunc_csv.content)
        assert len(trunc_csv_rows) - 1 == 2

        res_trunc_json = client.get(
            "/api/logs/export",
            params={"format": "json", "q": prefix, "max_rows": 2},
        )
        assert res_trunc_json.status_code == 200, res_trunc_json.text
        assert res_trunc_json.headers["x-omnigate-truncated"] == "true"
        assert len(res_trunc_json.json()) == 2
    finally:
        _run_async(_cleanup())


def test_logs_export_respects_rbac_data_scope_own(client: TestClient):
    ts = int(time.time() * 1000)
    prefix = f"r5_ue02_rbac_{ts}"
    role_code = f"r5_scoped_{ts}"
    user_a_name = f"r5_user_a_{ts}"
    user_empty_name = f"r5_user_empty_{ts}"
    req_a = f"{prefix}_app_a"
    req_b = f"{prefix}_app_b"

    app_a = client.post(
        "/api/keys",
        json={"name": f"r5-app-a-{ts}", "budget_cny": 10.0, "model_access_mode": "all"},
    ).json()
    app_b = client.post(
        "/api/keys",
        json={"name": f"r5-app-b-{ts}", "budget_cny": 10.0, "model_access_mode": "all"},
    ).json()

    async def _seed_rbac() -> None:
        async with AsyncSessionLocal() as db:
            role = Role(
                code=role_code,
                name="R5 Scoped Log Exporter",
                data_scope="own",
                permissions_json=json.dumps(["logs:read"]),
            )
            user_a = AdminUser(
                username=user_a_name,
                display_name="R5 Scoped User A",
                password_hash=hash_password("TempPass123!"),
                role=role_code,
                allowed_app_ids_json=json.dumps([app_a["id"]]),
                active=True,
                token_version=1,
            )
            user_empty = AdminUser(
                username=user_empty_name,
                display_name="R5 Scoped Empty User",
                password_hash=hash_password("TempPass123!"),
                role=role_code,
                allowed_app_ids_json=json.dumps([]),
                active=True,
                token_version=1,
            )
            db.add_all(
                [
                    role,
                    user_a,
                    user_empty,
                    AuditLog(
                        request_id=req_a,
                        key_value=app_a["key_masked"],
                        logical_model="mock-gpt-4o",
                        provider_name="mock",
                        status_code=200,
                        prompt_preview=f"{prefix} app A",
                    ),
                    AuditLog(
                        request_id=req_b,
                        key_value=app_b["key_masked"],
                        logical_model="mock-gpt-4o",
                        provider_name="mock",
                        status_code=200,
                        prompt_preview=f"{prefix} app B",
                    ),
                ]
            )
            await db.commit()

    async def _cleanup_rbac() -> None:
        async with AsyncSessionLocal() as db:
            await db.execute(delete(AuditLog).where(AuditLog.request_id.in_([req_a, req_b])))
            await db.execute(delete(AdminUser).where(AdminUser.username.in_([user_a_name, user_empty_name])))
            await db.execute(delete(Role).where(Role.code == role_code))
            await db.commit()

    _run_async(_seed_rbac())
    orig_auth = settings.omnigate_admin_auth_enabled
    try:
        settings.omnigate_admin_auth_enabled = True
        token_a, _ = create_admin_token(user_a_name, role=role_code, token_version=1)
        headers_a = {"Authorization": f"Bearer {token_a}"}

        # JSON export sees ONLY app_a
        res_json = client.get("/api/logs/export", params={"format": "json", "q": prefix}, headers=headers_a)
        assert res_json.status_code == 200, res_json.text
        assert [r["request_id"] for r in res_json.json()] == [req_a]

        # CSV export sees ONLY app_a
        res_csv = client.get("/api/logs/export", params={"format": "csv", "q": prefix}, headers=headers_a)
        assert res_csv.status_code == 200, res_csv.text
        csv_rows = _parse_bom_csv(res_csv.content)
        rid_idx = csv_rows[0].index("Request ID")
        assert [row[rid_idx] for row in csv_rows[1:]] == [req_a]

        # Scoped user with 0 apps gets valid empty CSV & JSON
        token_empty, _ = create_admin_token(user_empty_name, role=role_code, token_version=1)
        headers_empty = {"Authorization": f"Bearer {token_empty}"}

        res_empty_json = client.get("/api/logs/export", params={"format": "json", "q": prefix}, headers=headers_empty)
        assert res_empty_json.status_code == 200, res_empty_json.text
        assert res_empty_json.json() == []
        assert res_empty_json.headers["x-omnigate-truncated"] == "false"

        res_empty_csv = client.get("/api/logs/export", params={"format": "csv", "q": prefix}, headers=headers_empty)
        assert res_empty_csv.status_code == 200, res_empty_csv.text
        empty_csv_rows = _parse_bom_csv(res_empty_csv.content)
        assert len(empty_csv_rows) == 1  # header row only
        assert res_empty_csv.headers["x-omnigate-truncated"] == "false"
    finally:
        settings.omnigate_admin_auth_enabled = orig_auth
        client.delete(f"/api/keys/{app_a['id']}")
        client.delete(f"/api/keys/{app_b['id']}")
        _run_async(_cleanup_rbac())


# ==================== R5-UE-10: ADMIN AUDIT LOGS PAGINATION, SEARCH & TIME WINDOW ====================


def test_admin_audit_logs_pagination_search_hours_and_export(client: TestClient):
    ts = int(time.time() * 1000)
    marker = f"r5_ue10_{ts}"
    now = datetime.now(timezone.utc)
    seeded_ids: list[int] = []

    async def _seed() -> None:
        async with AsyncSessionLocal() as db:
            rows = [
                AdminAuditLog(
                    actor_username=f"alice_{marker}",
                    actor_role="super_admin",
                    action="model.update",
                    resource_type="model",
                    resource_name=f"res1_{marker}",
                    detail="updated pricing 100% ok",
                    client_ip="10.0.1.11",
                    created_at=now - timedelta(hours=1),
                ),
                AdminAuditLog(
                    actor_username="bob",
                    actor_role="ops",
                    action="provider.create",
                    resource_type="provider",
                    resource_name=f"res2_{marker}",
                    detail="=HYPERLINK(\"http://evil\") added",
                    client_ip="10.0.1.22",
                    created_at=now - timedelta(hours=2),
                ),
                AdminAuditLog(
                    actor_username="charlie",
                    actor_role="ops",
                    action="model.delete",
                    resource_type="model",
                    resource_name=f"res3_{marker}",
                    detail="cleaned up",
                    client_ip="10.0.1.33",
                    created_at=now - timedelta(hours=3),
                ),
                AdminAuditLog(
                    actor_username="dave",
                    actor_role="ops",
                    action="model.update",
                    resource_type="model",
                    resource_name=f"res4_{marker}_old",
                    detail="old change outside 24h",
                    client_ip="10.0.1.44",
                    created_at=now - timedelta(hours=48),
                ),
            ]
            db.add_all(rows)
            await db.commit()
            for r in rows:
                seeded_ids.append(r.id)

    async def _cleanup() -> None:
        async with AsyncSessionLocal() as db:
            if seeded_ids:
                await db.execute(delete(AdminAuditLog).where(AdminAuditLog.id.in_(seeded_ids)))
                await db.commit()

    _run_async(_seed())
    try:
        # 1. paginated=true with q, hours=24, limit=2, offset=0 -> 3 recent matches total, 2 on page 1
        res_p1 = client.get(
            "/api/admin-audit-logs",
            params={"paginated": "true", "q": marker, "hours": 24, "limit": 2, "offset": 0},
        )
        assert res_p1.status_code == 200, res_p1.text
        body_p1 = res_p1.json()
        assert body_p1["total"] == 3
        assert body_p1["limit"] == 2
        assert body_p1["offset"] == 0
        assert [r["resource_name"] for r in body_p1["items"]] == [f"res3_{marker}", f"res2_{marker}"]

        # Page 2 (offset=2) returns the remaining 1 recent match
        res_p2 = client.get(
            "/api/admin-audit-logs",
            params={"paginated": "true", "q": marker, "hours": 24, "limit": 2, "offset": 2},
        )
        assert res_p2.status_code == 200, res_p2.text
        body_p2 = res_p2.json()
        assert body_p2["total"] == 3
        assert [r["resource_name"] for r in body_p2["items"]] == [f"res1_{marker}"]

        # 2. hours=0 includes the 48h-old record too (total=4), resource_type=model narrows to 3
        res_all_time = client.get(
            "/api/admin-audit-logs",
            params={"paginated": "true", "q": marker, "hours": 0, "resource_type": "model", "limit": 10},
        )
        assert res_all_time.status_code == 200, res_all_time.text
        body_all_time = res_all_time.json()
        assert body_all_time["total"] == 3
        assert [r["resource_name"] for r in body_all_time["items"]] == [
            f"res4_{marker}_old",
            f"res3_{marker}",
            f"res1_{marker}",
        ]

        # 3. Search across client_ip & literal '%' LIKE escape safety
        res_ip = client.get("/api/admin-audit-logs", params={"q": "10.0.1.33", "hours": 24})
        assert res_ip.status_code == 200, res_ip.text
        assert isinstance(res_ip.json(), list)
        assert any(r["resource_name"] == f"res3_{marker}" for r in res_ip.json())

        res_pct = client.get(
            "/api/admin-audit-logs",
            params={"paginated": "true", "q": "100%", "hours": 24},
        )
        assert res_pct.status_code == 200, res_pct.text
        pct_names = [r["resource_name"] for r in res_pct.json()["items"]]
        assert f"res1_{marker}" in pct_names
        assert f"res2_{marker}" not in pct_names

        # 4. Backward compatibility: paginated=false returns a plain list
        res_plain = client.get(
            "/api/admin-audit-logs",
            params={"paginated": "false", "q": marker, "hours": 24, "limit": 2, "offset": 0},
        )
        assert res_plain.status_code == 200, res_plain.text
        plain_body = res_plain.json()
        assert isinstance(plain_body, list)
        assert [r["resource_name"] for r in plain_body] == [f"res3_{marker}", f"res2_{marker}"]

        # 5. CSV export uses identical q + hours + resource_type filter & escapes formulas
        res_export = client.get(
            "/api/admin-audit-logs/export",
            params={"q": marker, "hours": 24},
        )
        assert res_export.status_code == 200, res_export.text
        assert res_export.headers["x-omnigate-truncated"] == "false"
        csv_rows = _parse_bom_csv(res_export.content)
        header = csv_rows[0]
        res_name_idx = header.index("操作对象")
        detail_idx = header.index("变更明细")
        exported_names = [row[res_name_idx] for row in csv_rows[1:]]
        assert exported_names == [f"res3_{marker}", f"res2_{marker}", f"res1_{marker}"]
        # Formula injection neutralized on res2 detail
        res2_row = next(row for row in csv_rows[1:] if row[res_name_idx] == f"res2_{marker}")
        assert res2_row[detail_idx].startswith("'=HYPERLINK(")

        # Export with resource_type=provider narrows to 1 row
        res_export_prov = client.get(
            "/api/admin-audit-logs/export",
            params={"q": marker, "hours": 24, "resource_type": "provider"},
        )
        assert res_export_prov.status_code == 200, res_export_prov.text
        prov_rows = _parse_bom_csv(res_export_prov.content)
        assert [row[res_name_idx] for row in prov_rows[1:]] == [f"res2_{marker}"]
    finally:
        _run_async(_cleanup())
