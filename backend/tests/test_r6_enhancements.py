from __future__ import annotations

import asyncio
import json
import time
from typing import Any

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import delete, select

from app.config import settings
from app.core.security import create_admin_token, hash_password
from app.db.database import AsyncSessionLocal
from app.db.models import AdminAuditLog, AdminUser, AuditLog, Role, VirtualKey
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


# ==================== R6-UE-04: EXACT PROVIDER / DEPARTMENT / CALLER_USER FILTERS ====================


def test_logs_and_export_exact_provider_department_caller_user_filters(client: TestClient):
    ts = int(time.time() * 1000)
    marker = f"r6_ue04_{ts}"
    prov_exact = f"prov_exact_{ts}"
    prov_super = f"prov_exact_{ts}_backup"
    dept_exact = f"dept_fin_{ts}"
    dept_super = f"dept_fin_{ts}_sub"
    caller_exact = f"alice_{ts}"
    caller_super = f"alice_{ts}_bot"

    req_exact = f"{marker}_exact"
    req_prompt_decoy = f"{marker}_prompt_decoy"
    req_substring_decoy = f"{marker}_substring_decoy"
    req_partial_match = f"{marker}_partial_match"
    all_rids = [req_exact, req_prompt_decoy, req_substring_decoy, req_partial_match]

    async def _seed() -> None:
        async with AsyncSessionLocal() as db:
            db.add_all(
                [
                    AuditLog(
                        request_id=req_exact,
                        key_value="og-key-r6-1",
                        logical_model="mock-gpt-4o",
                        provider_name=prov_exact,
                        status_code=200,
                        department=dept_exact,
                        caller_user=caller_exact,
                        prompt_preview=f"{marker} exact target row",
                    ),
                    # Contains all exact values inside prompt_preview ONLY -> must NOT match exact filters
                    AuditLog(
                        request_id=req_prompt_decoy,
                        key_value="og-key-r6-2",
                        logical_model="mock-gpt-4o",
                        provider_name="other_provider",
                        status_code=200,
                        department="other_dept",
                        caller_user="other_user",
                        prompt_preview=(
                            f"{marker} mentions {prov_exact} and {dept_exact} and {caller_exact} in prompt"
                        ),
                    ),
                    # Superstring column values -> must NOT match exact equality filters
                    AuditLog(
                        request_id=req_substring_decoy,
                        key_value="og-key-r6-3",
                        logical_model="mock-gpt-4o",
                        provider_name=prov_super,
                        status_code=200,
                        department=dept_super,
                        caller_user=caller_super,
                        prompt_preview=f"{marker} superstring decoy",
                    ),
                    # Matches provider_exact + dept_exact, but different caller_user
                    AuditLog(
                        request_id=req_partial_match,
                        key_value="og-key-r6-4",
                        logical_model="mock-gpt-4o",
                        provider_name=prov_exact,
                        status_code=200,
                        department=dept_exact,
                        caller_user=f"bob_{ts}",
                        prompt_preview=f"{marker} same provider & dept, different caller",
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
        # Sanity check: q=marker sees all 4 rows
        res_all = client.get("/api/logs", params={"q": marker})
        assert res_all.status_code == 200, res_all.text
        assert {r["request_id"] for r in res_all.json()} == set(all_rids)

        # 1. Exact provider filter (with surrounding whitespace) on /api/logs & /api/logs/export
        res_prov = client.get("/api/logs", params={"provider": f"  {prov_exact}  "})
        assert res_prov.status_code == 200, res_prov.text
        assert {r["request_id"] for r in res_prov.json()} == {req_exact, req_partial_match}

        res_prov_exp = client.get(
            "/api/logs/export",
            params={"format": "json", "provider": prov_exact},
        )
        assert res_prov_exp.status_code == 200, res_prov_exp.text
        assert {r["request_id"] for r in res_prov_exp.json()} == {req_exact, req_partial_match}

        # 2. Exact department filter on /api/logs (paginated) & /api/logs/export
        res_dept = client.get("/api/logs", params={"department": dept_exact, "paginated": "true"})
        assert res_dept.status_code == 200, res_dept.text
        dept_body = res_dept.json()
        assert dept_body["total"] == 2
        assert {r["request_id"] for r in dept_body["items"]} == {req_exact, req_partial_match}

        res_dept_exp = client.get(
            "/api/logs/export",
            params={"format": "json", "department": f" {dept_exact} "},
        )
        assert res_dept_exp.status_code == 200, res_dept_exp.text
        assert {r["request_id"] for r in res_dept_exp.json()} == {req_exact, req_partial_match}

        # 3. Exact caller_user filter on /api/logs & /api/logs/export (no prompt/superstring false positives)
        res_caller = client.get("/api/logs", params={"caller_user": caller_exact})
        assert res_caller.status_code == 200, res_caller.text
        assert [r["request_id"] for r in res_caller.json()] == [req_exact]

        res_caller_exp = client.get(
            "/api/logs/export",
            params={"format": "json", "caller_user": f" {caller_exact} "},
        )
        assert res_caller_exp.status_code == 200, res_caller_exp.text
        assert [r["request_id"] for r in res_caller_exp.json()] == [req_exact]

        # 4. Combined exact provider + department + caller_user filter
        res_combined = client.get(
            "/api/logs",
            params={
                "provider": prov_exact,
                "department": dept_exact,
                "caller_user": caller_exact,
            },
        )
        assert res_combined.status_code == 200, res_combined.text
        assert [r["request_id"] for r in res_combined.json()] == [req_exact]

        res_combined_exp = client.get(
            "/api/logs/export",
            params={
                "format": "json",
                "provider": prov_exact,
                "department": dept_exact,
                "caller_user": caller_exact,
            },
        )
        assert res_combined_exp.status_code == 200, res_combined_exp.text
        assert [r["request_id"] for r in res_combined_exp.json()] == [req_exact]
    finally:
        _run_async(_cleanup())


# ==================== R6-UE-07: ATOMIC BATCH APP KEY ENABLE / DISABLE ====================


def test_batch_key_status_toggles_atomically_with_single_audit_log(client: TestClient):
    ts = int(time.time() * 1000)
    audit_ids_before: set[int] = set()

    async def _snapshot_audits() -> None:
        async with AsyncSessionLocal() as db:
            rows = (
                await db.execute(
                    select(AdminAuditLog.id).where(AdminAuditLog.action == "key.batch_status")
                )
            ).scalars().all()
            audit_ids_before.update(rows)

    async def _fetch_states(key_ids: list[int]) -> dict[int, bool]:
        async with AsyncSessionLocal() as db:
            rows = (
                await db.execute(select(VirtualKey).where(VirtualKey.id.in_(key_ids)))
            ).scalars().all()
            return {int(r.id): bool(r.active) for r in rows}

    async def _fetch_new_audits() -> list[AdminAuditLog]:
        async with AsyncSessionLocal() as db:
            rows = (
                await db.execute(
                    select(AdminAuditLog)
                    .where(AdminAuditLog.action == "key.batch_status")
                    .order_by(AdminAuditLog.id)
                )
            ).scalars().all()
            return [r for r in rows if r.id not in audit_ids_before]

    async def _cleanup(key_ids: list[int]) -> None:
        async with AsyncSessionLocal() as db:
            new_audits = (
                await db.execute(
                    select(AdminAuditLog.id).where(AdminAuditLog.action == "key.batch_status")
                )
            ).scalars().all()
            to_delete = [aid for aid in new_audits if aid not in audit_ids_before]
            if to_delete:
                await db.execute(delete(AdminAuditLog).where(AdminAuditLog.id.in_(to_delete)))
            if key_ids:
                await db.execute(delete(VirtualKey).where(VirtualKey.id.in_(key_ids)))
            await db.commit()

    _run_async(_snapshot_audits())

    k1 = client.post("/api/keys", json={"name": f"r6-key-1-{ts}", "budget_cny": 10.0}).json()
    k2 = client.post("/api/keys", json={"name": f"r6-key-2-{ts}", "budget_cny": 10.0}).json()
    k3 = client.post("/api/keys", json={"name": f"r6-key-untouched-{ts}", "budget_cny": 10.0}).json()
    all_key_ids = [k1["id"], k2["id"], k3["id"]]
    expected_ids = sorted([k1["id"], k2["id"]])

    try:
        # 1. Disable k1 & k2 atomically with duplicate + non-existent IDs mixed in
        res_disable = client.post(
            "/api/keys/batch-status",
            json={
                "key_ids": [k2["id"], k1["id"], k1["id"], 99999999],
                "active": False,
            },
        )
        assert res_disable.status_code == 200, res_disable.text
        assert res_disable.json() == {
            "ok": True,
            "updated_count": 2,
            "skipped_count": 0,
            "active": False,
            "key_ids": expected_ids,
        }

        states = _run_async(_fetch_states(all_key_ids))
        assert states[k1["id"]] is False
        assert states[k2["id"]] is False
        assert states[k3["id"]] is True

        audits = _run_async(_fetch_new_audits())
        assert len(audits) == 1
        assert audits[0].action == "key.batch_status"
        assert audits[0].resource_type == "app"
        assert "active=False" in audits[0].detail
        assert "count=2" in audits[0].detail

        # 2. Re-enable k1 & k2 atomically as global admin
        res_enable = client.post(
            "/api/keys/batch-status",
            json={"key_ids": [k1["id"], k2["id"]], "active": True},
        )
        assert res_enable.status_code == 200, res_enable.text
        assert res_enable.json() == {
            "ok": True,
            "updated_count": 2,
            "skipped_count": 0,
            "active": True,
            "key_ids": expected_ids,
        }

        states_after = _run_async(_fetch_states(all_key_ids))
        assert states_after[k1["id"]] is True
        assert states_after[k2["id"]] is True
        assert states_after[k3["id"]] is True

        audits_after = _run_async(_fetch_new_audits())
        assert len(audits_after) == 2
        assert "active=True" in audits_after[1].detail
    finally:
        _run_async(_cleanup(all_key_ids))


def test_batch_key_status_rbac_scope_and_non_global_reenable_skip_protection(client: TestClient):
    ts = int(time.time() * 1000)
    role_code = f"r6_dev_own_{ts}"
    user_name = f"r6_dev_user_{ts}"
    audit_ids_before: set[int] = set()

    k_own_1 = client.post("/api/keys", json={"name": f"r6-own-1-{ts}", "budget_cny": 10.0}).json()
    k_own_2 = client.post("/api/keys", json={"name": f"r6-own-2-{ts}", "budget_cny": 10.0}).json()
    k_other = client.post("/api/keys", json={"name": f"r6-other-{ts}", "budget_cny": 10.0}).json()
    all_key_ids = [k_own_1["id"], k_own_2["id"], k_other["id"]]

    async def _seed_rbac() -> None:
        async with AsyncSessionLocal() as db:
            existing_audits = (
                await db.execute(
                    select(AdminAuditLog.id).where(AdminAuditLog.action == "key.batch_status")
                )
            ).scalars().all()
            audit_ids_before.update(existing_audits)

            role = Role(
                code=role_code,
                name="R6 Own-Scope App Writer",
                data_scope="own",
                permissions_json=json.dumps(["apps:read", "apps:write"]),
            )
            user = AdminUser(
                username=user_name,
                display_name="R6 Scoped Dev",
                password_hash=hash_password("TempPass123!"),
                role=role_code,
                allowed_app_ids_json=json.dumps([k_own_1["id"], k_own_2["id"]]),
                active=True,
                token_version=1,
            )
            db.add_all([role, user])
            await db.commit()

    async def _fetch_states() -> dict[int, bool]:
        async with AsyncSessionLocal() as db:
            rows = (
                await db.execute(select(VirtualKey).where(VirtualKey.id.in_(all_key_ids)))
            ).scalars().all()
            return {int(r.id): bool(r.active) for r in rows}

    async def _fetch_new_audits() -> list[AdminAuditLog]:
        async with AsyncSessionLocal() as db:
            rows = (
                await db.execute(
                    select(AdminAuditLog)
                    .where(AdminAuditLog.action == "key.batch_status")
                    .order_by(AdminAuditLog.id)
                )
            ).scalars().all()
            return [r for r in rows if r.id not in audit_ids_before]

    async def _cleanup() -> None:
        async with AsyncSessionLocal() as db:
            new_audits = (
                await db.execute(
                    select(AdminAuditLog.id).where(AdminAuditLog.action == "key.batch_status")
                )
            ).scalars().all()
            to_delete = [aid for aid in new_audits if aid not in audit_ids_before]
            if to_delete:
                await db.execute(delete(AdminAuditLog).where(AdminAuditLog.id.in_(to_delete)))
            await db.execute(delete(VirtualKey).where(VirtualKey.id.in_(all_key_ids)))
            await db.execute(delete(AdminUser).where(AdminUser.username == user_name))
            await db.execute(delete(Role).where(Role.code == role_code))
            await db.commit()

    _run_async(_seed_rbac())
    orig_auth = settings.omnigate_admin_auth_enabled
    try:
        settings.omnigate_admin_auth_enabled = True
        token, _ = create_admin_token(user_name, role=role_code, token_version=1)
        headers = {"Authorization": f"Bearer {token}"}

        # 1. Non-global user disables k_own_1 and attempts to include k_other (out of scope)
        #    -> k_own_1 disabled, k_other ignored/untouched
        res_dis = client.post(
            "/api/keys/batch-status",
            json={"key_ids": [k_own_1["id"], k_other["id"]], "active": False},
            headers=headers,
        )
        assert res_dis.status_code == 200, res_dis.text
        assert res_dis.json() == {
            "ok": True,
            "updated_count": 1,
            "skipped_count": 0,
            "active": False,
            "key_ids": [k_own_1["id"]],
        }
        states = _run_async(_fetch_states())
        assert states[k_own_1["id"]] is False
        assert states[k_own_2["id"]] is True
        assert states[k_other["id"]] is True

        # 2. Non-global user attempts to re-enable [k_own_1 (disabled), k_own_2 (active), k_other (out of scope)]
        #    -> k_own_1 MUST be skipped (skipped_count=1) and remain inactive; k_own_2 updated; k_other ignored
        res_reenable = client.post(
            "/api/keys/batch-status",
            json={"key_ids": [k_own_1["id"], k_own_2["id"], k_other["id"]], "active": True},
            headers=headers,
        )
        assert res_reenable.status_code == 200, res_reenable.text
        assert res_reenable.json() == {
            "ok": True,
            "updated_count": 1,
            "skipped_count": 1,
            "active": True,
            "key_ids": [k_own_2["id"]],
        }
        states_after = _run_async(_fetch_states())
        assert states_after[k_own_1["id"]] is False
        assert states_after[k_own_2["id"]] is True
        assert states_after[k_other["id"]] is True

        # 3. Attempting to re-enable ONLY a disabled key -> updated_count=0, skipped_count=1, no new audit log
        audits_before_only_skipped = len(_run_async(_fetch_new_audits()))
        res_only_skipped = client.post(
            "/api/keys/batch-status",
            json={"key_ids": [k_own_1["id"]], "active": True},
            headers=headers,
        )
        assert res_only_skipped.status_code == 200, res_only_skipped.text
        assert res_only_skipped.json() == {
            "ok": True,
            "updated_count": 0,
            "skipped_count": 1,
            "active": True,
            "key_ids": [],
        }
        assert len(_run_async(_fetch_new_audits())) == audits_before_only_skipped
        assert _run_async(_fetch_states())[k_own_1["id"]] is False
    finally:
        settings.omnigate_admin_auth_enabled = orig_auth
        _run_async(_cleanup())


def test_batch_key_status_validation_and_zero_matches(client: TestClient):
    res_empty = client.post("/api/keys/batch-status", json={"key_ids": [], "active": False})
    assert res_empty.status_code == 422

    res_too_many = client.post(
        "/api/keys/batch-status",
        json={"key_ids": list(range(1, 202)), "active": False},
    )
    assert res_too_many.status_code == 422

    res_none = client.post("/api/keys/batch-status", json={"key_ids": [99999997], "active": True})
    assert res_none.status_code == 200, res_none.text
    assert res_none.json() == {
        "ok": True,
        "updated_count": 0,
        "skipped_count": 0,
        "active": True,
        "key_ids": [],
    }
