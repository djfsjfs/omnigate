from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
import logging
from typing import Any

from app.core.plugin_engine import PIPELINE_STAGES, PluginBlockError, PluginContext, plugin_manager
from app.db.database import AsyncSessionLocal

logger = logging.getLogger("omnigate.kernel")


class GatewayKernel:
    """Microkernel execution spine enforcing non-bypassable gateway invariants.

    Guarantees:
    1. Stage-ordered plugin execution (1..6) cannot be bypassed or reordered across stages.
    2. Concurrency slots & inflight budget reservations are always released on block, error, or 499 cancel.
    3. Detached streaming/WS finalization tasks are tracked, shielded from ASGI cancellation, and drained on shutdown.
    """

    def __init__(self) -> None:
        self._detached_tasks: set[asyncio.Task[Any]] = set()

    def track_task(self, coro: Awaitable[Any]) -> asyncio.Task[Any]:
        task = asyncio.create_task(coro)  # type: ignore[arg-type]
        self._detached_tasks.add(task)
        task.add_done_callback(self._detached_tasks.discard)
        return task

    async def run_after_response_isolated(
        self,
        ctx: PluginContext,
        *,
        release_after: bool = True,
        on_release: Callable[[PluginContext], None] | None = None,
    ) -> None:
        """Run post-response billing/audit/cache on a fresh AsyncSession with guaranteed resource release."""
        from app.plugins import auth_quota_plugin

        try:
            async with AsyncSessionLocal() as isolated_db:
                ctx.db = isolated_db
                await plugin_manager.run_after_response(ctx)
        except Exception as exc:
            logger.warning("[OmniGate Kernel] isolated after_response error (%s): %s", ctx.request_id, exc)
        finally:
            if release_after:
                if on_release is not None:
                    on_release(ctx)
                else:
                    auth_quota_plugin.release_for_ctx(ctx)

    async def finalize_shielded(
        self,
        ctx: PluginContext,
        *,
        release_after: bool = True,
    ) -> None:
        """Shield finalization against client disconnect (499) / CancelledError so billing & release always complete."""
        task = self.track_task(self.run_after_response_isolated(ctx, release_after=release_after))
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            # Let the detached task finish committing billing & releasing slots in the background
            pass

    async def run_before_request_guarded(self, ctx: PluginContext) -> None:
        """Execute Stage 1..4 pre-request pipeline with guaranteed slot/budget release on any failure."""
        from app.plugins import auth_quota_plugin

        try:
            await plugin_manager.run_before_request(ctx)
        except PluginBlockError:
            try:
                await plugin_manager.run_after_response(ctx)
            finally:
                auth_quota_plugin.release_for_ctx(ctx)
            raise
        except BaseException:
            auth_quota_plugin.release_for_ctx(ctx)
            raise

    async def drain_detached_tasks(self, timeout_sec: float = 5.0) -> int:
        pending = [t for t in list(self._detached_tasks) if not t.done()]
        if not pending:
            return 0
        try:
            await asyncio.wait_for(asyncio.gather(*pending, return_exceptions=True), timeout=timeout_sec)
        except asyncio.TimeoutError:
            logger.warning("[OmniGate Kernel] timed out draining %d detached finalize tasks", len(pending))
        return len(pending)

    def status_snapshot(self) -> dict[str, Any]:
        return {
            "pipeline_stages": len(PIPELINE_STAGES),
            "stage_order": [s.id for s in PIPELINE_STAGES],
            "invariants": [
                "locked_6_stage_order",
                "atomic_concurrency_slot_release",
                "two_phase_budget_reservation",
                "shielded_499_disconnect_settlement",
            ],
            "pending_finalize_tasks": len(self._detached_tasks),
        }


gateway_kernel = GatewayKernel()
