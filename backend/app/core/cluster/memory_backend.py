from __future__ import annotations

from collections import deque
import time
from typing import Any

from app.core.cluster.base import ClusterBackend, EventCallback


class MemoryClusterBackend(ClusterBackend):
    """Zero-dependency single-node coordination backend (default for local development)."""

    backend_name = "memory"
    is_distributed = False

    def __init__(self) -> None:
        # lock_name -> (token, expires_at_mono)
        self._locks: dict[str, tuple[str, float]] = {}
        # flag_key -> (value, expires_at_mono)
        self._flags: dict[str, tuple[str, float]] = {}
        # sw_key -> deque[(ts_mono, member_id)]
        self._windows: dict[str, deque[tuple[float, str]]] = {}
        # bucket -> {request_id: ts_mono}
        self._concurrency: dict[str, dict[str, float]] = {}
        # bucket -> {request_id: (ts_mono, amount)}
        self._budgets: dict[str, dict[str, tuple[float, float]]] = {}
        self._subscriber_cb: EventCallback | None = None

    def reset_all(self) -> None:
        self._locks.clear()
        self._flags.clear()
        self._windows.clear()
        self._concurrency.clear()
        self._budgets.clear()

    async def acquire_lock(self, name: str, *, ttl_ms: int, token: str) -> bool:
        now = time.monotonic()
        cur = self._locks.get(name)
        if cur is not None and cur[1] > now and cur[0] != token:
            return False
        self._locks[name] = (token, now + max(100, int(ttl_ms)) / 1000.0)
        return True

    async def release_lock(self, name: str, *, token: str) -> bool:
        cur = self._locks.get(name)
        if cur is None:
            return True
        if cur[0] != token:
            return False
        self._locks.pop(name, None)
        return True

    async def set_flag(self, key: str, *, ttl_seconds: int, value: str = "1") -> None:
        now = time.monotonic()
        if len(self._flags) > 10_000:
            expired = [k for k, (_, exp) in list(self._flags.items()) if exp <= now]
            for ek in expired:
                self._flags.pop(ek, None)
        self._flags[key] = (value, now + max(1, int(ttl_seconds)))

    async def has_flag(self, key: str) -> bool:
        entry = self._flags.get(key)
        if entry is None:
            return False
        if entry[1] > time.monotonic():
            return True
        self._flags.pop(key, None)
        return False

    async def delete_flag(self, key: str) -> None:
        self._flags.pop(key, None)

    def _prune_window(self, key: str, window_seconds: int) -> deque[tuple[float, str]]:
        now = time.monotonic()
        dq = self._windows.get(key)
        if dq is None:
            return deque()
        cutoff = now - max(1, int(window_seconds))
        while dq and dq[0][0] < cutoff:
            dq.popleft()
        if not dq:
            self._windows.pop(key, None)
        return dq

    async def sliding_window_count(self, key: str, *, window_seconds: int) -> int:
        return len(self._prune_window(key, window_seconds))

    async def sliding_window_hit(
        self,
        key: str,
        *,
        window_seconds: int,
        member_id: str,
    ) -> int:
        dq = self._prune_window(key, window_seconds)
        dq.append((time.monotonic(), member_id))
        self._windows[key] = dq
        return len(dq)

    async def sliding_window_clear(self, key: str) -> None:
        self._windows.pop(key, None)

    def _prune_concurrency(self, bucket: str, stale_ttl_seconds: int) -> dict[str, float]:
        now = time.monotonic()
        slot_map = self._concurrency.get(bucket)
        if not slot_map:
            return {}
        cutoff = now - max(30, int(stale_ttl_seconds))
        for rid in [k for k, ts in slot_map.items() if ts < cutoff]:
            slot_map.pop(rid, None)
        if not slot_map:
            self._concurrency.pop(bucket, None)
            return {}
        return slot_map

    async def acquire_concurrency_slot(
        self,
        bucket: str,
        request_id: str,
        *,
        max_concurrency: int,
        stale_ttl_seconds: int = 600,
    ) -> tuple[bool, int]:
        slot_map = self._prune_concurrency(bucket, stale_ttl_seconds)
        if max_concurrency > 0 and len(slot_map) >= max_concurrency and request_id not in slot_map:
            return False, len(slot_map)
        if bucket not in self._concurrency:
            self._concurrency[bucket] = {}
        self._concurrency[bucket][request_id] = time.monotonic()
        return True, len(self._concurrency[bucket])

    async def release_concurrency_slot(self, bucket: str, request_id: str) -> None:
        slot_map = self._concurrency.get(bucket)
        if not slot_map:
            return
        slot_map.pop(request_id, None)
        if not slot_map:
            self._concurrency.pop(bucket, None)

    async def get_concurrency_count(self, bucket: str, *, stale_ttl_seconds: int = 600) -> int:
        return len(self._prune_concurrency(bucket, stale_ttl_seconds))

    def _prune_budget(self, bucket: str, stale_ttl_seconds: int) -> dict[str, tuple[float, float]]:
        now = time.monotonic()
        bmap = self._budgets.get(bucket)
        if not bmap:
            return {}
        cutoff = now - max(30, int(stale_ttl_seconds))
        for rid in [k for k, (ts, _) in bmap.items() if ts < cutoff]:
            bmap.pop(rid, None)
        if not bmap:
            self._budgets.pop(bucket, None)
            return {}
        return bmap

    async def reserve_budget_amount(
        self,
        bucket: str,
        request_id: str,
        *,
        amount: float,
        available_limit: float,
        stale_ttl_seconds: int = 600,
    ) -> tuple[bool, float]:
        bmap = self._prune_budget(bucket, stale_ttl_seconds)
        existing_amt = bmap.get(request_id, (0.0, 0.0))[1]
        cur_total = sum(v[1] for v in bmap.values()) - existing_amt
        if amount > 0 and (cur_total + amount) > available_limit + 1e-9:
            return False, round(cur_total + existing_amt, 6)
        if bucket not in self._budgets:
            self._budgets[bucket] = {}
        self._budgets[bucket][request_id] = (time.monotonic(), max(0.0, float(amount)))
        return True, round(cur_total + max(0.0, float(amount)), 6)

    async def release_budget_amount(self, bucket: str, request_id: str) -> None:
        bmap = self._budgets.get(bucket)
        if not bmap:
            return
        bmap.pop(request_id, None)
        if not bmap:
            self._budgets.pop(bucket, None)

    async def get_reserved_budget(self, bucket: str, *, stale_ttl_seconds: int = 600) -> float:
        bmap = self._prune_budget(bucket, stale_ttl_seconds)
        return round(sum(v[1] for v in bmap.values()), 6)

    async def publish_event(self, scope: str, payload: dict[str, Any]) -> None:
        # Standalone single process does not need cross-node fan-out
        return None

    async def start_subscriber(self, callback: EventCallback) -> None:
        self._subscriber_cb = callback

    async def stop_subscriber(self) -> None:
        self._subscriber_cb = None

    async def health_check(self) -> tuple[bool, str, dict[str, Any]]:
        return (
            True,
            "单机本地内存协调模式（开发/零依赖默认）",
            {
                "active_locks": len(self._locks),
                "active_flags": len(self._flags),
                "concurrency_buckets": len(self._concurrency),
            },
        )
