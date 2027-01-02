from __future__ import annotations

import asyncio
import copy
import time
from typing import Any
from unittest.mock import patch

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import delete, select

from app.config import settings
from app.core.plugin_engine import plugin_manager
from app.core.providers import provider_registry
from app.core.security import encrypt_secret
from app.db.database import AsyncSessionLocal
from app.db.models import Provider, ProviderApiKey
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


# ==================== R3-UE-02: PROBE ALL ENABLED KEYS ON A PROVIDER ====================


def test_health_check_all_keys_probes_every_enabled_ready_key(client: TestClient):
    ts = int(time.time() * 1000)
    provider_name = f"r3_ue02_provider_{ts}"
    created_ids: dict[str, int] = {}

    async def _seed() -> None:
        async with AsyncSessionLocal() as db:
            provider = Provider(
                name=provider_name,
                adapter_type="openai",
                base_url="https://api.openai.com/v1",
                enabled=True,
            )
            db.add(provider)
            await db.flush()

            k1 = ProviderApiKey(
                provider_id=provider.id,
                label="primary-ok",
                api_key=encrypt_secret("sk-r3-key-ok-1111"),
                enabled=True,
                priority=1,
            )
            k2 = ProviderApiKey(
                provider_id=provider.id,
                label="backup-fail",
                api_key=encrypt_secret("sk-r3-key-fail-2222"),
                enabled=True,
                priority=2,
            )
            k3 = ProviderApiKey(
                provider_id=provider.id,
                label="disabled-skip",
                api_key=encrypt_secret("sk-r3-key-disabled-3333"),
                enabled=False,
                priority=3,
            )
            k4 = ProviderApiKey(
                provider_id=provider.id,
                label="empty-not-ready",
                api_key="",
                enabled=True,
                priority=4,
            )
            db.add_all([k1, k2, k3, k4])
            await db.commit()
            created_ids["provider_id"] = provider.id
            created_ids["k1"] = k1.id
            created_ids["k2"] = k2.id
            created_ids["k3"] = k3.id
            created_ids["k4"] = k4.id

    async def _fetch_keys() -> dict[int, ProviderApiKey]:
        async with AsyncSessionLocal() as db:
            rows = (
                await db.execute(
                    select(ProviderApiKey).where(ProviderApiKey.provider_id == created_ids["provider_id"])
                )
            ).scalars().all()
            return {r.id: r for r in rows}

    async def _cleanup() -> None:
        async with AsyncSessionLocal() as db:
            await db.execute(
                delete(ProviderApiKey).where(ProviderApiKey.provider_id == created_ids["provider_id"])
            )
            await db.execute(delete(Provider).where(Provider.id == created_ids["provider_id"]))
            await db.commit()

    _run_async(_seed())
    try:
        adapter = provider_registry.get("openai")
        probed_labels: list[str] = []

        async def _fake_probe(p: Provider, key: ProviderApiKey | None = None) -> tuple[bool, str, list[str]]:
            assert key is not None
            probed_labels.append(key.label)
            if key.label == "primary-ok":
                return True, "连通正常 (200 OK)", ["gpt-4o", "gpt-4o-mini"]
            return False, "401 Unauthorized: invalid key", []

        with patch.object(adapter, "probe_and_fetch_models", side_effect=_fake_probe):
            res = client.post(
                f"/api/providers/health-check?provider_id={created_ids['provider_id']}&all_keys=true"
            )
        assert res.status_code == 200, res.text
        data = res.json()

        # Only the 2 enabled & ready keys should be probed
        assert set(probed_labels) == {"primary-ok", "backup-fail"}
        assert data["checked"] == 2
        assert data["healthy"] == 1
        assert data["unhealthy"] == 1
        assert data["checked_count"] == 2
        assert data["healthy_count"] == 1
        assert len(data["results"]) == 2

        by_key_id = {item["key_id"]: item for item in data["results"]}
        assert set(by_key_id.keys()) == {created_ids["k1"], created_ids["k2"]}

        item_ok = by_key_id[created_ids["k1"]]
        assert item_ok["provider_id"] == created_ids["provider_id"]
        assert item_ok["provider_name"] == provider_name
        assert item_ok["key_label"] == "primary-ok"
        assert item_ok["ok"] is True
        assert item_ok["latency_ms"] >= 1
        assert item_ok["message"] == "连通正常 (200 OK)"

        item_fail = by_key_id[created_ids["k2"]]
        assert item_fail["provider_id"] == created_ids["provider_id"]
        assert item_fail["provider_name"] == provider_name
        assert item_fail["key_label"] == "backup-fail"
        assert item_fail["ok"] is False
        assert item_fail["latency_ms"] >= 1
        assert item_fail["message"] == "401 Unauthorized: invalid key"

        # Verify DB persistence for every probed key (and untouched for disabled/unready keys)
        db_keys = _run_async(_fetch_keys())
        assert db_keys[created_ids["k1"]].last_health_status == "ok"
        assert db_keys[created_ids["k1"]].last_health_latency_ms >= 1
        assert db_keys[created_ids["k1"]].last_checked_at is not None

        assert db_keys[created_ids["k2"]].last_health_status == "error"
        assert db_keys[created_ids["k2"]].last_health_latency_ms >= 1
        assert db_keys[created_ids["k2"]].last_checked_at is not None

        assert db_keys[created_ids["k3"]].last_checked_at is None
        assert db_keys[created_ids["k4"]].last_checked_at is None

        # Verify backward compatibility when all_keys=false (default): probes only ready_keys[0]
        probed_labels.clear()
        with patch.object(adapter, "probe_and_fetch_models", side_effect=_fake_probe):
            res_default = client.post(
                f"/api/providers/health-check?provider_id={created_ids['provider_id']}"
            )
        assert res_default.status_code == 200, res_default.text
        default_data = res_default.json()
        assert probed_labels == ["primary-ok"]
        assert default_data["checked_count"] == 1
        assert default_data["healthy_count"] == 1
        assert len(default_data["results"]) == 1
        assert default_data["results"][0]["key_label"] == "primary-ok"
    finally:
        _run_async(_cleanup())


def test_health_check_all_keys_handles_per_key_exception(client: TestClient):
    ts = int(time.time() * 1000)
    provider_name = f"r3_ue02_exc_{ts}"
    created_ids: dict[str, int] = {}

    async def _seed() -> None:
        async with AsyncSessionLocal() as db:
            provider = Provider(
                name=provider_name,
                adapter_type="openai",
                base_url="https://api.openai.com/v1",
                enabled=True,
            )
            db.add(provider)
            await db.flush()
            k1 = ProviderApiKey(
                provider_id=provider.id,
                label="good-key",
                api_key=encrypt_secret("sk-r3-good-key"),
                enabled=True,
                priority=1,
            )
            k2 = ProviderApiKey(
                provider_id=provider.id,
                label="boom-key",
                api_key=encrypt_secret("sk-r3-boom-key"),
                enabled=True,
                priority=2,
            )
            db.add_all([k1, k2])
            await db.commit()
            created_ids["provider_id"] = provider.id
            created_ids["k1"] = k1.id
            created_ids["k2"] = k2.id

    async def _cleanup() -> None:
        async with AsyncSessionLocal() as db:
            await db.execute(
                delete(ProviderApiKey).where(ProviderApiKey.provider_id == created_ids["provider_id"])
            )
            await db.execute(delete(Provider).where(Provider.id == created_ids["provider_id"]))
            await db.commit()

    _run_async(_seed())
    try:
        adapter = provider_registry.get("openai")

        async def _flaky_probe(p: Provider, key: ProviderApiKey | None = None) -> tuple[bool, str, list[str]]:
            if key and key.label == "boom-key":
                raise RuntimeError("upstream timeout")
            return True, "ok", ["gpt-4o"]

        with patch.object(adapter, "probe_and_fetch_models", side_effect=_flaky_probe):
            res = client.post(
                f"/api/providers/health-check?provider_id={created_ids['provider_id']}&all_keys=true"
            )
        assert res.status_code == 200, res.text
        body = res.json()
        assert body["checked"] == 2
        assert body["healthy"] == 1
        assert body["unhealthy"] == 1

        by_id = {r["key_id"]: r for r in body["results"]}
        assert by_id[created_ids["k1"]]["ok"] is True
        assert by_id[created_ids["k2"]]["ok"] is False
        assert "upstream timeout" in by_id[created_ids["k2"]]["message"]
    finally:
        _run_async(_cleanup())


# ==================== R3-UE-05: EXPOSE PLUGIN FACTORY DEFAULTS ON GET /api/plugins ====================


def test_list_plugins_exposes_immutable_factory_defaults(client: TestClient):
    res = client.get("/api/plugins")
    assert res.status_code == 200, res.text
    plugins = res.json()
    assert len(plugins) > 0

    registered_by_name = {p.name: p for p in plugin_manager.all_plugins()}
    assert len(plugins) == len(registered_by_name)

    for item in plugins:
        name = item["name"]
        plugin_obj = registered_by_name[name]
        assert "default_priority" in item
        assert "default_fail_mode" in item
        assert "default_config" in item
        assert isinstance(item["default_priority"], int)
        assert isinstance(item["default_fail_mode"], str)
        assert isinstance(item["default_config"], dict)
        assert item["default_priority"] == int(plugin_obj.default_priority)
        assert item["default_fail_mode"] == str(plugin_obj.default_fail_mode)
        assert item["default_config"] == plugin_obj.default_config

    # Verify modifying a plugin's live config/priority/fail_mode does NOT mutate its factory defaults
    target_name = "response_cache"
    orig_item = next(p for p in plugins if p["name"] == target_name)
    orig_plugin_obj = registered_by_name[target_name]
    snapshot_default_priority = orig_item["default_priority"]
    snapshot_default_fail_mode = orig_item["default_fail_mode"]
    snapshot_default_config = copy.deepcopy(orig_item["default_config"])

    modified_priority = 45 if orig_item["priority"] != 45 else 44
    modified_fail_mode = "closed" if orig_item["fail_mode"] == "open" else "open"
    modified_config = {
        **copy.deepcopy(orig_item["config"]),
        "ttl_seconds": 120,
        "max_entries": 55,
        "cache_reasoning_models": False,
    }

    try:
        patch_res = client.patch(
            f"/api/plugins/{target_name}",
            json={
                "priority": modified_priority,
                "fail_mode": modified_fail_mode,
                "config": modified_config,
            },
        )
        assert patch_res.status_code == 200, patch_res.text

        after_res = client.get("/api/plugins")
        assert after_res.status_code == 200, after_res.text
        updated_item = next(p for p in after_res.json() if p["name"] == target_name)

        # Live settings changed
        assert updated_item["priority"] == modified_priority
        assert updated_item["fail_mode"] == modified_fail_mode
        assert updated_item["config"]["ttl_seconds"] == 120
        assert updated_item["config"]["max_entries"] == 55
        assert updated_item["config"]["cache_reasoning_models"] is False

        # Factory defaults remain untouched in both API response and in-memory plugin instance
        assert updated_item["default_priority"] == snapshot_default_priority
        assert updated_item["default_fail_mode"] == snapshot_default_fail_mode
        assert updated_item["default_config"] == snapshot_default_config
        assert orig_plugin_obj.default_config == snapshot_default_config
    finally:
        client.patch(
            f"/api/plugins/{target_name}",
            json={
                "enabled": orig_item["enabled"],
                "priority": orig_item["priority"],
                "fail_mode": orig_item["fail_mode"],
                "config": orig_item["config"],
            },
        )
