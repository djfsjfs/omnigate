from __future__ import annotations

from collections import defaultdict


class ConcurrencyLimiter:
    """In-flight per-app concurrency tracker (safe across SSE streaming & cancellation)."""

    def __init__(self) -> None:
        # app_id -> set[request_id]
        self._active: dict[int, set[str]] = defaultdict(set)

    def acquire(self, app_id: int, request_id: str, max_concurrency: int) -> tuple[bool, int]:
        bucket = self._active[app_id]
        if max_concurrency > 0 and len(bucket) >= max_concurrency and request_id not in bucket:
            return False, len(bucket)
        bucket.add(request_id)
        return True, len(bucket)

    def release(self, app_id: int, request_id: str) -> None:
        bucket = self._active.get(app_id)
        if not bucket:
            return
        bucket.discard(request_id)
        if not bucket:
            self._active.pop(app_id, None)

    def get_active(self, app_id: int) -> int:
        return len(self._active.get(app_id, ()))

    def snapshot(self) -> dict[int, int]:
        return {app_id: len(reqs) for app_id, reqs in self._active.items() if reqs}

    def reset(self) -> None:
        self._active.clear()


concurrency_limiter = ConcurrencyLimiter()
