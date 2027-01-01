from __future__ import annotations

from collections import defaultdict
import time


class ConcurrencyLimiter:
    """In-flight per-app concurrency tracker with stale-TTL eviction (safe across early SSE disconnects)."""

    def __init__(self, stale_ttl_seconds: float = 600.0) -> None:
        # app_id -> {request_id: acquired_monotonic_ts}
        self._active: dict[int, dict[str, float]] = defaultdict(dict)
        self.stale_ttl_seconds = max(30.0, float(stale_ttl_seconds))

    def _prune_bucket(self, app_id: int, now: float) -> dict[str, float] | None:
        bucket = self._active.get(app_id)
        if not bucket:
            return None
        cutoff = now - self.stale_ttl_seconds
        stale_ids = [rid for rid, ts in bucket.items() if ts < cutoff]
        for rid in stale_ids:
            bucket.pop(rid, None)
        if not bucket:
            self._active.pop(app_id, None)
            return None
        return bucket

    def acquire(self, app_id: int, request_id: str, max_concurrency: int) -> tuple[bool, int]:
        now = time.monotonic()
        self._prune_bucket(app_id, now)
        bucket = self._active[app_id]
        if max_concurrency > 0 and len(bucket) >= max_concurrency and request_id not in bucket:
            return False, len(bucket)
        bucket[request_id] = now
        return True, len(bucket)

    def release(self, app_id: int, request_id: str) -> None:
        bucket = self._active.get(app_id)
        if not bucket:
            return
        bucket.pop(request_id, None)
        if not bucket:
            self._active.pop(app_id, None)

    def get_active(self, app_id: int) -> int:
        bucket = self._prune_bucket(app_id, time.monotonic())
        return len(bucket) if bucket else 0

    def snapshot(self) -> dict[int, int]:
        now = time.monotonic()
        out: dict[int, int] = {}
        for app_id in list(self._active.keys()):
            bucket = self._prune_bucket(app_id, now)
            if bucket:
                out[app_id] = len(bucket)
        return out

    def reset(self) -> None:
        self._active.clear()

    async def acquire_async(self, app_id: int, request_id: str, max_concurrency: int) -> tuple[bool, int]:
        from app.core.cluster import cluster_manager

        if cluster_manager.is_distributed:
            try:
                return await cluster_manager.acquire_concurrency_slot(
                    f"app:{int(app_id)}",
                    request_id,
                    max_concurrency=int(max_concurrency),
                    stale_ttl_seconds=int(self.stale_ttl_seconds),
                )
            except Exception:
                pass
        return self.acquire(app_id, request_id, max_concurrency)

    async def release_async(self, app_id: int, request_id: str) -> None:
        self.release(app_id, request_id)
        from app.core.cluster import cluster_manager

        if cluster_manager.is_distributed:
            try:
                await cluster_manager.release_concurrency_slot(f"app:{int(app_id)}", request_id)
            except Exception:
                pass

    async def get_active_async(self, app_id: int) -> int:
        from app.core.cluster import cluster_manager

        if cluster_manager.is_distributed:
            try:
                return await cluster_manager.get_concurrency_count(
                    f"app:{int(app_id)}",
                    stale_ttl_seconds=int(self.stale_ttl_seconds),
                )
            except Exception:
                pass
        return self.get_active(app_id)


concurrency_limiter = ConcurrencyLimiter()
