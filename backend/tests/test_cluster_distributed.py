from __future__ import annotations

import os
import tempfile

if "OMNIGATE_DATABASE_URL" not in os.environ:
    _tmp_cl_db = os.path.join(tempfile.gettempdir(), "omnigate_test_cluster.db")
    if os.path.exists(_tmp_cl_db):
        os.remove(_tmp_cl_db)
    os.environ["OMNIGATE_DATABASE_URL"] = f"sqlite+aiosqlite:///{_tmp_cl_db.replace(os.sep, '/')}"

from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx
import pytest
from sqlalchemy import delete as sa_delete, select

from app.config import settings
from app.core.batch_runner import batch_runner
from app.core.circuit_breaker import CircuitBreakerRegistry
from app.core.cluster import (
    ClusterManager,
    MemoryClusterBackend,
    cluster_manager,
    create_cluster_backend,
    list_cluster_backends,
    register_cluster_backend,
)
from app.core.cluster.base import EventCallback
from app.core.concurrency import concurrency_limiter
from app.core.log_storage import InlineBlobStore, LocalFsBlobStore, log_storage
from app.core.plugin_engine import plugin_manager
from app.core.plugin_loader import load_external_plugins, sync_external_plugins_from_db
from app.core.security import (
    create_admin_token,
    login_rate_limiter,
    revoke_admin_token_async,
)
from app.db.database import AsyncSessionLocal
from app.db.models import BatchJob, ExternalPluginSource
from app.main import app


class _SharedBusClusterBackend(MemoryClusterBackend):
    """Simulates a real shared Redis cluster backend across multiple virtual nodes in-process."""

    backend_name = "shared_sim"
    is_distributed = True

    def __init__(self) -> None:
        super().__init__()
        self._callbacks: list[EventCallback] = []

    async def publish_event(self, scope: str, payload: dict[str, Any]) -> None:
        for cb in list(self._callbacks):
            await cb(scope, dict(payload))

    async def start_subscriber(self, callback: EventCallback) -> None:
        if callback not in self._callbacks:
            self._callbacks.append(callback)

    async def stop_subscriber(self) -> None:
        self._callbacks.clear()


def test_cluster_registry_and_preflight_warnings(tmp_path: Path) -> None:
    assert {"memory", "redis"}.issubset(set(list_cluster_backends()))
    register_cluster_backend("custom_sim_test", _SharedBusClusterBackend)
    assert isinstance(create_cluster_backend("custom_sim_test", strict=True), _SharedBusClusterBackend)
    with pytest.raises(ValueError):
        create_cluster_backend("unknown_cluster_xyz", strict=True)

    prev_mode = settings.omnigate_cluster_mode
    settings.omnigate_cluster_mode = "distributed"
    try:
        mgr = ClusterManager(backend=MemoryClusterBackend(), node_id="preflight-node")
        warns = mgr.preflight_warnings()
        # With default SQLite + memory backend + default dev secret, preflight must warn clearly
        assert any("OMNIGATE_REDIS_URL" in w for w in warns)
        assert any("SQLite" in w for w in warns)
        assert any("OMNIGATE_SECRET_KEY" in w for w in warns)
    finally:
        settings.omnigate_cluster_mode = prev_mode


@pytest.mark.asyncio
async def test_two_node_locks_pubsub_concurrency_budget_and_breaker() -> None:
    shared = _SharedBusClusterBackend()
    node_a = ClusterManager(backend=shared, node_id="node-A")
    node_b = ClusterManager(backend=shared, node_id="node-B")

    received_a: list[dict[str, Any]] = []
    received_b: list[dict[str, Any]] = []
    breaker_b = CircuitBreakerRegistry()

    async def _on_a(payload: dict[str, Any]) -> None:
        received_a.append(payload)

    async def _on_b(payload: dict[str, Any]) -> None:
        received_b.append(payload)

    async def _on_b_cb(payload: dict[str, Any]) -> None:
        breaker_b.apply_cluster_event(payload)

    node_a.register_reload_handler("plugins", _on_a)
    node_b.register_reload_handler("plugins", _on_b)
    node_b.register_reload_handler("circuit_breaker", _on_b_cb)

    await node_a.start()
    await node_b.start()
    try:
        # 1. Distributed lock (leader election): Node A wins, Node B cannot steal or unlock
        tok_a = await node_a.acquire_lock("scheduler:sunset_finops", ttl_ms=5000)
        assert tok_a is not None
        assert await node_b.acquire_lock("scheduler:sunset_finops", ttl_ms=5000) is None
        await node_b.release_lock("scheduler:sunset_finops", "wrong-token")
        assert await node_b.acquire_lock("scheduler:sunset_finops", ttl_ms=5000) is None
        await node_a.release_lock("scheduler:sunset_finops", tok_a)
        tok_b = await node_b.acquire_lock("scheduler:sunset_finops", ttl_ms=5000)
        assert tok_b is not None

        # 2. Cross-node Pub/Sub config hot-sync (origin skips its own echo, peer receives immediately)
        await node_a.broadcast_reload("plugins", {"plugin": "rate_limit"})
        assert len(received_a) == 0
        assert len(received_b) == 1 and received_b[0]["plugin"] == "rate_limit"

        # 3. Cross-node circuit breaker sync
        await node_a.broadcast_reload("circuit_breaker", {"channel": "prov:k1", "action": "force_open"})
        assert breaker_b.get_status("prov:k1") == "OPEN"
        await node_a.broadcast_reload("circuit_breaker", {"channel": "prov:k1", "action": "force_close"})
        assert breaker_b.get_status("prov:k1") == "CLOSED"

        # 4. Cross-node concurrency limiter (cap = 2 across Node A + Node B)
        ok1, c1 = await node_a.acquire_concurrency_slot("app:99", "req-1", max_concurrency=2)
        ok2, c2 = await node_b.acquire_concurrency_slot("app:99", "req-2", max_concurrency=2)
        ok3, c3 = await node_a.acquire_concurrency_slot("app:99", "req-3", max_concurrency=2)
        assert (ok1, c1) == (True, 1)
        assert (ok2, c2) == (True, 2)
        assert (ok3, c3) == (False, 2)
        await node_b.release_concurrency_slot("app:99", "req-2")
        ok4, c4 = await node_a.acquire_concurrency_slot("app:99", "req-3", max_concurrency=2)
        assert (ok4, c4) == (True, 2)

        # 5. Cross-node inflight budget reservation (limit = 0.01)
        b1, tot1 = await node_a.reserve_budget_amount("app:99", "req-1", amount=0.006, available_limit=0.01)
        b2, tot2 = await node_b.reserve_budget_amount("app:99", "req-2", amount=0.006, available_limit=0.01)
        assert b1 is True and tot1 == pytest.approx(0.006)
        assert b2 is False and tot2 == pytest.approx(0.006)
        await node_a.release_budget_amount("app:99", "req-1")
        b3, tot3 = await node_b.reserve_budget_amount("app:99", "req-2", amount=0.006, available_limit=0.01)
        assert b3 is True and tot3 == pytest.approx(0.006)
    finally:
        await node_a.stop()
        await node_b.stop()


@pytest.mark.asyncio
async def test_distributed_jwt_revocation_login_limit_batch_lease_and_plugin_sync(tmp_path: Path) -> None:
    shared = _SharedBusClusterBackend()
    await cluster_manager.reconfigure(shared, node_id="node-dist-1")
    prev_auth = settings.omnigate_admin_auth_enabled
    prev_blob = log_storage.blob_store
    try:
        async with app.router.lifespan_context(app):
            # 1. Distributed JWT jti revocation visible across cluster
            token, _ = create_admin_token("admin", role="super_admin", token_version=1)
            assert await revoke_admin_token_async(token) is True
            import json as _json, base64 as _b64

            p_seg = token.split(".")[1]
            p_seg += "=" * (-len(p_seg) % 4)
            jti = _json.loads(_b64.urlsafe_b64decode(p_seg))["jti"]
            assert await cluster_manager.has_flag(f"jwt_revoked:{jti}") is True

            # 2. Distributed login brute-force protection
            rkey = "10.0.0.1:distuser"
            await login_rate_limiter.clear_async(rkey)
            for _ in range(5):
                await login_rate_limiter.record_failure_async(rkey)
            allowed, retry_after = await login_rate_limiter.check_allowed_async(rkey)
            assert allowed is False and retry_after > 0
            await login_rate_limiter.clear_async(rkey)
            allowed2, _ = await login_rate_limiter.check_allowed_async(rkey)
            assert allowed2 is True

            # 3. Distributed concurrency wrapper via concurrency_limiter
            ok1, _ = await concurrency_limiter.acquire_async(777, "r-a", 1)
            ok2, _ = await concurrency_limiter.acquire_async(777, "r-b", 1)
            assert ok1 is True and ok2 is False
            await concurrency_limiter.release_async(777, "r-a")
            assert await concurrency_limiter.get_active_async(777) == 0

            # 4. Rolling-restart safe BatchJob lease recovery:
            # Peer active job must survive; stale-heartbeat job must be reaped.
            now = datetime.now(timezone.utc)
            async with AsyncSessionLocal() as db:
                db.add_all(
                    [
                        BatchJob(
                            batch_id="batch_peer_alive",
                            name="Peer Alive",
                            app_id=1,
                            app_name="Test",
                            model_name="chat-fast",
                            status="running",
                            worker_id="peer-node-99",
                            heartbeat_at=now,
                        ),
                        BatchJob(
                            batch_id="batch_dead_stale",
                            name="Dead Stale",
                            app_id=1,
                            app_name="Test",
                            model_name="chat-fast",
                            status="running",
                            worker_id="dead-node-00",
                            heartbeat_at=now - timedelta(minutes=10),
                        ),
                    ]
                )
                await db.commit()

            reaped = await batch_runner.reap_stale_leased_jobs(own_node_only=True)
            assert reaped >= 1
            async with AsyncSessionLocal() as db:
                alive_row = (
                    await db.execute(select(BatchJob).where(BatchJob.batch_id == "batch_peer_alive"))
                ).scalar_one()
                dead_row = (
                    await db.execute(select(BatchJob).where(BatchJob.batch_id == "batch_dead_stale"))
                ).scalar_one()
                assert alive_row.status == "running"
                assert dead_row.status == "failed"
                await db.execute(
                    sa_delete(BatchJob).where(BatchJob.batch_id.in_(["batch_peer_alive", "batch_dead_stale"]))
                )
                await db.commit()

            # 5. DB-backed ExternalPluginSource cluster sync
            sample_code = (
                "from app.core.plugin_engine import BasePlugin, PluginContext\n"
                "class ClusterSyncDemoPlugin(BasePlugin):\n"
                "    name = 'cluster_sync_demo_plugin'\n"
                "    title = 'Cluster Sync Demo'\n"
                "    default_priority = 48\n"
                "    phase = 'pre'\n"
                "    async def before_request(self, ctx: PluginContext, config: dict) -> str | None:\n"
                "        return 'ok'\n"
            )
            ext_dir = tmp_path / "ext_plugins_sync"
            async with AsyncSessionLocal() as db:
                db.add(ExternalPluginSource(filename="cluster_sync_demo.py", code=sample_code, updated_by="admin"))
                await db.commit()
                res = await sync_external_plugins_from_db(db, custom_dir=ext_dir)
                assert any(p["name"] == "cluster_sync_demo_plugin" for p in res["loaded"])
                assert (ext_dir / "cluster_sync_demo.py").exists()
                await db.execute(
                    sa_delete(ExternalPluginSource).where(ExternalPluginSource.filename == "cluster_sync_demo.py")
                )
                await db.commit()
                await sync_external_plugins_from_db(db, deleted_filename="cluster_sync_demo.py", custom_dir=ext_dir)
                assert not (ext_dir / "cluster_sync_demo.py").exists()
            load_external_plugins()

            # 6. /health & /health/ready expose distributed cluster status & preflight warnings
            await log_storage.reconfigure(blob_store=LocalFsBlobStore(tmp_path / "local_warn_test"))
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                h_res = await client.get("/health")
                assert h_res.status_code == 200
                cl = h_res.json()["cluster"]
                assert cl["mode"] == "distributed"
                assert cl["backend"] == "shared_sim"
                assert cl["distributed"] is True
                assert cl["node_id"] == "node-dist-1"
                assert any("s3" in w for w in cl["preflight_warnings"])

                r_res = await client.get("/health/ready")
                assert r_res.status_code == 200
                assert r_res.json()["checks"]["cluster"] == "distributed:shared_sim:ok"
    finally:
        settings.omnigate_admin_auth_enabled = prev_auth
        await log_storage.reconfigure(blob_store=prev_blob if prev_blob else InlineBlobStore())
        await cluster_manager.reconfigure(MemoryClusterBackend())
