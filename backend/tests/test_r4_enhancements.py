from __future__ import annotations

import asyncio
import time
from typing import Any

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import delete, select

from app.config import settings
from app.db.database import AsyncSessionLocal
from app.db.models import AdminAuditLog, Provider, ProviderModel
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


# ==================== R4-UE-02: SELECTIVE MODULES EXPORT ON GET /api/config/export ====================


def test_config_export_full_bundle_when_modules_omitted_or_empty(client: TestClient):
    for url in ("/api/config/export", "/api/config/export?modules="):
        res = client.get(url)
        assert res.status_code == 200, res.text
        data = res.json()
        assert data["schema_version"] == "omnigate.config.v1"
        assert "exported_at" in data
        assert "note" in data
        assert "selected_modules" not in data
        for key in ("plugins", "prompts", "routing_rules", "roles", "menus"):
            assert key in data
            assert isinstance(data[key], list)


def test_config_export_selective_modules_returns_only_requested_sections(client: TestClient):
    res = client.get("/api/config/export?modules=plugins,prompts")
    assert res.status_code == 200, res.text
    data = res.json()

    assert data["schema_version"] == "omnigate.config.v1"
    assert "exported_at" in data
    assert "note" in data
    assert data["selected_modules"] == ["plugins", "prompts"]
    assert isinstance(data["plugins"], list)
    assert isinstance(data["prompts"], list)
    assert "routing_rules" not in data
    assert "roles" not in data
    assert "menus" not in data

    # Duplicate / whitespace / mixed-case module names are normalized and deduplicated
    res2 = client.get("/api/config/export?modules= Roles , menus , roles ")
    assert res2.status_code == 200, res2.text
    data2 = res2.json()
    assert data2["selected_modules"] == ["menus", "roles"]
    assert isinstance(data2["roles"], list)
    assert isinstance(data2["menus"], list)
    assert "plugins" not in data2
    assert "prompts" not in data2
    assert "routing_rules" not in data2

    # Selective bundle remains directly compatible with POST /api/config/import (dry_run)
    imp_res = client.post("/api/config/import", json={"bundle": data, "dry_run": True})
    assert imp_res.status_code == 200, imp_res.text


@pytest.mark.parametrize(
    "bad_query",
    [
        "unknown_module",
        "plugins,unknown_module",
        ",,,",
        "   ",
    ],
)
def test_config_export_selective_modules_rejects_invalid_specs(client: TestClient, bad_query: str):
    res = client.get("/api/config/export", params={"modules": bad_query})
    assert res.status_code == 400, res.text


# ==================== R4-UE-06: ATOMIC BATCH MODEL ENABLE / DISABLE ====================


def test_batch_model_status_toggles_atomically_and_persists(client: TestClient):
    ts = int(time.time() * 1000)
    provider_name = f"r4_ue06_provider_{ts}"
    created: dict[str, int] = {}
    audit_ids_before: set[int] = set()

    async def _seed() -> None:
        async with AsyncSessionLocal() as db:
            existing_audits = (
                await db.execute(
                    select(AdminAuditLog.id).where(AdminAuditLog.action == "model.batch_status")
                )
            ).scalars().all()
            audit_ids_before.update(existing_audits)

            provider = Provider(
                name=provider_name,
                adapter_type="openai",
                base_url="https://api.openai.com/v1",
                enabled=True,
            )
            db.add(provider)
            await db.flush()

            m1 = ProviderModel(
                provider_id=provider.id,
                model_name=f"r4-model-a-{ts}",
                upstream_model="gpt-4o",
                enabled=True,
            )
            m2 = ProviderModel(
                provider_id=provider.id,
                model_name=f"r4-model-b-{ts}",
                upstream_model="gpt-4o-mini",
                enabled=True,
            )
            m3 = ProviderModel(
                provider_id=provider.id,
                model_name=f"r4-model-untouched-{ts}",
                upstream_model="gpt-4.1",
                enabled=True,
            )
            db.add_all([m1, m2, m3])
            await db.commit()
            created["provider_id"] = provider.id
            created["m1"] = m1.id
            created["m2"] = m2.id
            created["m3"] = m3.id

    async def _fetch_states() -> dict[int, bool]:
        async with AsyncSessionLocal() as db:
            rows = (
                await db.execute(
                    select(ProviderModel).where(ProviderModel.provider_id == created["provider_id"])
                )
            ).scalars().all()
            return {r.id: bool(r.enabled) for r in rows}

    async def _fetch_new_audits() -> list[AdminAuditLog]:
        async with AsyncSessionLocal() as db:
            rows = (
                await db.execute(
                    select(AdminAuditLog)
                    .where(AdminAuditLog.action == "model.batch_status")
                    .order_by(AdminAuditLog.id)
                )
            ).scalars().all()
            return [r for r in rows if r.id not in audit_ids_before]

    async def _cleanup() -> None:
        async with AsyncSessionLocal() as db:
            new_audits = (
                await db.execute(
                    select(AdminAuditLog.id).where(AdminAuditLog.action == "model.batch_status")
                )
            ).scalars().all()
            to_delete_audits = [aid for aid in new_audits if aid not in audit_ids_before]
            if to_delete_audits:
                await db.execute(delete(AdminAuditLog).where(AdminAuditLog.id.in_(to_delete_audits)))
            await db.execute(delete(ProviderModel).where(ProviderModel.provider_id == created["provider_id"]))
            await db.execute(delete(Provider).where(Provider.id == created["provider_id"]))
            await db.commit()

    _run_async(_seed())
    try:
        expected_ids = sorted([created["m1"], created["m2"]])

        # Disable m1 and m2 with duplicate ID and a non-existent ID mixed in
        res_disable = client.post(
            "/api/models/batch-status",
            json={
                "model_ids": [created["m2"], created["m1"], created["m1"], 99999999],
                "enabled": False,
            },
        )
        assert res_disable.status_code == 200, res_disable.text
        body_disable = res_disable.json()
        assert body_disable == {
            "ok": True,
            "updated_count": 2,
            "enabled": False,
            "model_ids": expected_ids,
        }

        states = _run_async(_fetch_states())
        assert states[created["m1"]] is False
        assert states[created["m2"]] is False
        assert states[created["m3"]] is True

        audits = _run_async(_fetch_new_audits())
        assert len(audits) == 1
        assert audits[0].action == "model.batch_status"
        assert audits[0].resource_type == "model"
        assert "enabled=False" in audits[0].detail
        assert "count=2" in audits[0].detail

        # Re-enable m1 and m2 atomically
        res_enable = client.post(
            "/api/models/batch-status",
            json={"model_ids": [created["m1"], created["m2"]], "enabled": True},
        )
        assert res_enable.status_code == 200, res_enable.text
        body_enable = res_enable.json()
        assert body_enable == {
            "ok": True,
            "updated_count": 2,
            "enabled": True,
            "model_ids": expected_ids,
        }

        states_after = _run_async(_fetch_states())
        assert states_after[created["m1"]] is True
        assert states_after[created["m2"]] is True
        assert states_after[created["m3"]] is True

        audits_after = _run_async(_fetch_new_audits())
        assert len(audits_after) == 2
        assert "enabled=True" in audits_after[1].detail
    finally:
        _run_async(_cleanup())


def test_batch_model_status_validation_and_zero_matches(client: TestClient):
    res_empty = client.post("/api/models/batch-status", json={"model_ids": [], "enabled": False})
    assert res_empty.status_code == 422

    res_too_many = client.post(
        "/api/models/batch-status",
        json={"model_ids": list(range(1, 202)), "enabled": False},
    )
    assert res_too_many.status_code == 422

    res_none = client.post("/api/models/batch-status", json={"model_ids": [99999997], "enabled": True})
    assert res_none.status_code == 200, res_none.text
    assert res_none.json() == {
        "ok": True,
        "updated_count": 0,
        "enabled": True,
        "model_ids": [],
    }
