from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any


@dataclass
class ClusterHealth:
    backend: str
    mode: str
    node_id: str
    ok: bool
    detail: str = ""
    warnings: list[str] = field(default_factory=list)
    stats: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "backend": self.backend,
            "mode": self.mode,
            "node_id": self.node_id,
            "ok": self.ok,
            "detail": self.detail,
            "warnings": self.warnings,
            "stats": self.stats,
        }


EventCallback = Callable[[str, dict[str, Any]], Awaitable[None]]


class ClusterBackend(ABC):
    """Pluggable coordination backend (Memory for standalone dev, Redis or custom for distributed cluster)."""

    backend_name: str = "memory"
    is_distributed: bool = False

    async def initialize(self) -> None:
        return None

    async def aclose(self) -> None:
        return None

    # ---- 1. Distributed Locks (Leader election, scheduler dedupe, alert cooldown) ----

    @abstractmethod
    async def acquire_lock(self, name: str, *, ttl_ms: int, token: str) -> bool:
        """Atomically acquire a named lock with TTL. Returns True if acquired."""

    @abstractmethod
    async def release_lock(self, name: str, *, token: str) -> bool:
        """Release a named lock only if owned by token."""

    # ---- 2. Shared TTL Flags (JWT jti revocation, TOTP replay guard) ----

    @abstractmethod
    async def set_flag(self, key: str, *, ttl_seconds: int, value: str = "1") -> None:
        """Set a shared expiring flag."""

    @abstractmethod
    async def has_flag(self, key: str) -> bool:
        """Check whether a shared flag currently exists and has not expired."""

    @abstractmethod
    async def delete_flag(self, key: str) -> None:
        """Delete a shared flag."""

    # ---- 3. Distributed Sliding-Window Counter (Login brute-force, end-user RPM, guards) ----

    @abstractmethod
    async def sliding_window_count(self, key: str, *, window_seconds: int) -> int:
        """Count active events in the sliding window without mutating it."""

    @abstractmethod
    async def sliding_window_hit(
        self,
        key: str,
        *,
        window_seconds: int,
        member_id: str,
    ) -> int:
        """Record an event in the sliding window and return the updated count."""

    @abstractmethod
    async def sliding_window_clear(self, key: str) -> None:
        """Clear all entries in a sliding window key."""

    # ---- 4. Distributed Concurrency Slots (Per-app in-flight concurrency limiter) ----

    @abstractmethod
    async def acquire_concurrency_slot(
        self,
        bucket: str,
        request_id: str,
        *,
        max_concurrency: int,
        stale_ttl_seconds: int = 600,
    ) -> tuple[bool, int]:
        """Atomically check & acquire a concurrency slot. Returns (acquired, active_count)."""

    @abstractmethod
    async def release_concurrency_slot(self, bucket: str, request_id: str) -> None:
        """Release an in-flight concurrency slot."""

    @abstractmethod
    async def get_concurrency_count(self, bucket: str, *, stale_ttl_seconds: int = 600) -> int:
        """Return current active concurrency count for bucket."""

    # ---- 5. Distributed In-Flight Budget Reservations (Prevent cross-node budget overrun) ----

    @abstractmethod
    async def reserve_budget_amount(
        self,
        bucket: str,
        request_id: str,
        *,
        amount: float,
        available_limit: float,
        stale_ttl_seconds: int = 600,
    ) -> tuple[bool, float]:
        """Atomically reserve amount if (current_reserved + amount <= available_limit). Returns (ok, total_reserved)."""

    @abstractmethod
    async def release_budget_amount(self, bucket: str, request_id: str) -> None:
        """Release a previously reserved budget amount."""

    @abstractmethod
    async def get_reserved_budget(self, bucket: str, *, stale_ttl_seconds: int = 600) -> float:
        """Return total currently reserved budget across cluster for bucket."""

    # ---- 6. Cross-Node Config / Control Event Bus (Pub/Sub) ----

    @abstractmethod
    async def publish_event(self, scope: str, payload: dict[str, Any]) -> None:
        """Broadcast a cluster coordination event to all nodes."""

    @abstractmethod
    async def start_subscriber(self, callback: EventCallback) -> None:
        """Start listening for cluster events and invoke callback(scope, payload)."""

    @abstractmethod
    async def stop_subscriber(self) -> None:
        """Stop the background event subscriber."""

    @abstractmethod
    async def health_check(self) -> tuple[bool, str, dict[str, Any]]:
        """Verify backend connectivity and return (ok, detail, stats)."""
