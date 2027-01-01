from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
import logging
import socket
from typing import Any
import uuid

from app.config import settings
from app.core.cluster.base import ClusterBackend, ClusterHealth
from app.core.cluster.memory_backend import MemoryClusterBackend
from app.core.cluster.redis_backend import RedisClusterBackend

logger = logging.getLogger("omnigate.cluster")

ClusterBackendFactory = Callable[[], ClusterBackend]
ReloadHandler = Callable[[dict[str, Any]], Awaitable[None]]

_CLUSTER_REGISTRY: dict[str, ClusterBackendFactory] = {}


def register_cluster_backend(name: str, factory: ClusterBackendFactory) -> None:
    key = (name or "").strip().lower()
    if not key:
        raise ValueError("集群协调后端名称不能为空")
    _CLUSTER_REGISTRY[key] = factory


def list_cluster_backends() -> list[str]:
    return sorted(_CLUSTER_REGISTRY.keys())


def _build_memory_cluster() -> ClusterBackend:
    return MemoryClusterBackend()


def _build_redis_cluster() -> ClusterBackend:
    url = (settings.omnigate_redis_url or "").strip()
    if not url:
        raise ValueError("启用 redis 集群协调后端前请配置 OMNIGATE_REDIS_URL")
    return RedisClusterBackend(url)


register_cluster_backend("memory", _build_memory_cluster)
register_cluster_backend("redis", _build_redis_cluster)


def create_cluster_backend(backend: str | None = None, *, strict: bool = False) -> ClusterBackend:
    raw = (backend if backend is not None else settings.omnigate_cluster_backend or "auto").strip().lower()
    if raw == "auto":
        if (settings.omnigate_redis_url or "").strip():
            raw = "redis"
        else:
            raw = "memory"
    factory = _CLUSTER_REGISTRY.get(raw)
    if factory is None:
        if strict:
            raise ValueError(f"未注册的集群协调后端: {raw}（可用: {', '.join(list_cluster_backends())}）")
        logger.warning("[OmniGate Cluster] unknown backend '%s', falling back to memory", raw)
        return MemoryClusterBackend()
    try:
        return factory()
    except Exception as exc:
        if strict:
            raise
        logger.warning("[OmniGate Cluster] failed to init backend '%s' (%s), falling back to memory", raw, exc)
        return MemoryClusterBackend()


def _default_node_id() -> str:
    explicit = (settings.omnigate_node_id or "").strip()
    if explicit:
        return explicit[:64]
    host = socket.gethostname()[:24] or "node"
    return f"{host}-{uuid.uuid4().hex[:8]}"


class ClusterManager:
    """Unified pluggable cluster coordinator: standalone zero-dependency by default, distributed by config."""

    def __init__(self, backend: ClusterBackend | None = None, *, node_id: str | None = None) -> None:
        self._node_id: str = node_id or _default_node_id()
        self._backend: ClusterBackend = backend or create_cluster_backend()
        self._handlers: dict[str, list[ReloadHandler]] = {}
        self._fallback_sync_task: asyncio.Task[Any] | None = None
        self._fallback_stop: asyncio.Event | None = None

    @property
    def node_id(self) -> str:
        return self._node_id

    @property
    def backend(self) -> ClusterBackend:
        return self._backend

    @property
    def is_distributed(self) -> bool:
        return bool(self._backend.is_distributed)

    @property
    def effective_mode(self) -> str:
        cfg_mode = (settings.omnigate_cluster_mode or "auto").strip().lower()
        if cfg_mode in {"standalone", "distributed"}:
            return cfg_mode
        return "distributed" if self._backend.is_distributed else "standalone"

    def register_reload_handler(self, scope: str, handler: ReloadHandler) -> None:
        handlers = self._handlers.setdefault(scope, [])
        if handler not in handlers:
            handlers.append(handler)

    def clear_reload_handlers(self) -> None:
        self._handlers.clear()

    async def reconfigure(self, backend: ClusterBackend, *, node_id: str | None = None) -> None:
        await self.stop()
        if node_id:
            self._node_id = node_id
        self._backend = backend
        await self.start()

    async def start(self) -> None:
        await self._backend.initialize()
        await self._backend.start_subscriber(self._on_cluster_event)
        for warning in self.preflight_warnings():
            logger.warning("[OmniGate Cluster Preflight] %s", warning)
        # Periodic safety fallback sync in distributed mode (heals transient Pub/Sub drops)
        if self.is_distributed and (self._fallback_sync_task is None or self._fallback_sync_task.done()):
            self._fallback_stop = asyncio.Event()
            self._fallback_sync_task = asyncio.create_task(self._periodic_fallback_sync())

    async def stop(self) -> None:
        if self._fallback_stop is not None:
            self._fallback_stop.set()
        if self._fallback_sync_task is not None and not self._fallback_sync_task.done():
            self._fallback_sync_task.cancel()
            try:
                await self._fallback_sync_task
            except asyncio.CancelledError:
                pass
        self._fallback_sync_task = None
        self._fallback_stop = None
        try:
            await self._backend.aclose()
        except Exception:
            pass

    async def _periodic_fallback_sync(self) -> None:
        interval = max(15, int(settings.omnigate_cluster_sync_interval_sec or 60))
        while self._fallback_stop is not None and not self._fallback_stop.is_set():
            try:
                await asyncio.wait_for(self._fallback_stop.wait(), timeout=interval)
                break
            except asyncio.TimeoutError:
                for scope in ("plugins", "log_storage", "otel", "quality", "replay", "alerts"):
                    for fn in list(self._handlers.get(scope, ())):
                        try:
                            await fn({"reason": "periodic_sync"})
                        except Exception as exc:
                            logger.debug("[OmniGate Cluster] periodic sync '%s' skipped: %s", scope, exc)

    async def _on_cluster_event(self, scope: str, payload: dict[str, Any]) -> None:
        if str(payload.get("origin_node") or "") == self._node_id:
            return
        for fn in list(self._handlers.get(scope, ())):
            try:
                await fn(payload)
            except Exception as exc:
                logger.warning("[OmniGate Cluster] reload handler '%s' failed: %s", scope, exc)

    async def broadcast_reload(self, scope: str, detail: dict[str, Any] | None = None) -> None:
        if not self._backend.is_distributed:
            return
        payload = {"origin_node": self._node_id, **(detail or {})}
        try:
            await self._backend.publish_event(scope, payload)
        except Exception as exc:
            logger.warning("[OmniGate Cluster] failed to broadcast '%s': %s", scope, exc)

    # ---- Convenience wrappers (Fail-Open safe on transient coordination errors) ----

    async def acquire_lock(self, name: str, *, ttl_ms: int, token: str | None = None) -> str | None:
        tok = token or f"{self._node_id}:{uuid.uuid4().hex[:8]}"
        try:
            ok = await self._backend.acquire_lock(name, ttl_ms=ttl_ms, token=tok)
            return tok if ok else None
        except Exception as exc:
            logger.warning("[OmniGate Cluster] acquire_lock(%s) failed: %s", name, exc)
            return None

    async def release_lock(self, name: str, token: str | None) -> None:
        if not token:
            return
        try:
            await self._backend.release_lock(name, token=token)
        except Exception:
            pass

    async def set_flag(self, key: str, *, ttl_seconds: int, value: str = "1") -> None:
        try:
            await self._backend.set_flag(key, ttl_seconds=ttl_seconds, value=value)
        except Exception as exc:
            logger.warning("[OmniGate Cluster] set_flag(%s) failed: %s", key, exc)

    async def has_flag(self, key: str) -> bool:
        try:
            return await self._backend.has_flag(key)
        except Exception as exc:
            logger.warning("[OmniGate Cluster] has_flag(%s) failed: %s", key, exc)
            return False

    async def delete_flag(self, key: str) -> None:
        try:
            await self._backend.delete_flag(key)
        except Exception:
            pass

    async def sliding_window_count(self, key: str, *, window_seconds: int) -> int:
        return await self._backend.sliding_window_count(key, window_seconds=window_seconds)

    async def sliding_window_hit(self, key: str, *, window_seconds: int, member_id: str) -> int:
        return await self._backend.sliding_window_hit(key, window_seconds=window_seconds, member_id=member_id)

    async def sliding_window_clear(self, key: str) -> None:
        await self._backend.sliding_window_clear(key)

    async def acquire_concurrency_slot(
        self,
        bucket: str,
        request_id: str,
        *,
        max_concurrency: int,
        stale_ttl_seconds: int = 600,
    ) -> tuple[bool, int]:
        return await self._backend.acquire_concurrency_slot(
            bucket,
            request_id,
            max_concurrency=max_concurrency,
            stale_ttl_seconds=stale_ttl_seconds,
        )

    async def release_concurrency_slot(self, bucket: str, request_id: str) -> None:
        await self._backend.release_concurrency_slot(bucket, request_id)

    async def get_concurrency_count(self, bucket: str, *, stale_ttl_seconds: int = 600) -> int:
        return await self._backend.get_concurrency_count(bucket, stale_ttl_seconds=stale_ttl_seconds)

    async def reserve_budget_amount(
        self,
        bucket: str,
        request_id: str,
        *,
        amount: float,
        available_limit: float,
        stale_ttl_seconds: int = 600,
    ) -> tuple[bool, float]:
        return await self._backend.reserve_budget_amount(
            bucket,
            request_id,
            amount=amount,
            available_limit=available_limit,
            stale_ttl_seconds=stale_ttl_seconds,
        )

    async def release_budget_amount(self, bucket: str, request_id: str) -> None:
        await self._backend.release_budget_amount(bucket, request_id)

    async def get_reserved_budget(self, bucket: str, *, stale_ttl_seconds: int = 600) -> float:
        return await self._backend.get_reserved_budget(bucket, stale_ttl_seconds=stale_ttl_seconds)

    # ---- Distributed Preflight Checks & Health ----

    def preflight_warnings(self) -> list[str]:
        if self.effective_mode != "distributed":
            return []
        warnings: list[str] = []
        if not self._backend.is_distributed:
            warnings.append("OMNIGATE_CLUSTER_MODE=distributed 但未激活分布式协调后端（请配置 OMNIGATE_REDIS_URL）")
        if (settings.omnigate_database_url or "").lower().startswith("sqlite"):
            warnings.append("分布式多副本部署不建议使用 SQLite，请切换 OMNIGATE_DATABASE_URL 为 PostgreSQL 或 MySQL")
        from app.core.log_storage import log_storage

        if log_storage.blob_store.backend_name == "local":
            warnings.append("分布式多副本部署请将对象存储切换为 s3（local 本地目录无法跨容器共享）")
        if settings.omnigate_secret_key == "omnigate-dev-secret-change-me-in-prod-2026":
            warnings.append("请为所有集群节点配置统一的高强度 OMNIGATE_SECRET_KEY，切勿使用默认开发密钥")
        return warnings

    def get_status(self) -> dict[str, Any]:
        return {
            "mode": self.effective_mode,
            "backend": self._backend.backend_name,
            "distributed": self.is_distributed,
            "node_id": self._node_id,
            "available_backends": list_cluster_backends(),
            "preflight_warnings": self.preflight_warnings(),
        }

    async def health_check(self) -> ClusterHealth:
        ok, detail, stats = await self._backend.health_check()
        return ClusterHealth(
            backend=self._backend.backend_name,
            mode=self.effective_mode,
            node_id=self._node_id,
            ok=ok,
            detail=detail,
            warnings=self.preflight_warnings(),
            stats=stats,
        )


cluster_manager = ClusterManager()
