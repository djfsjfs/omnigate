from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import logging
import os
import socket
from typing import Any

from sqlalchemy import or_, select, update

from app.core.async_protocols import TERMINAL_TASK_STATUSES
from app.core.task_service import poll_gateway_task, settle_gateway_task_once
from app.db.database import AsyncSessionLocal
from app.db.models import GatewayTask

logger = logging.getLogger("omnigate.async_reconciler")

_RECONCILE_BACKOFF_SECS = (15, 30, 60, 120, 300)
_LEASE_DURATION_SEC = 60


def _worker_lease_owner() -> str:
    return f"{socket.gethostname()}:{os.getpid()}"[:80]


def _as_utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


async def reconcile_due_async_tasks_once(*, batch_size: int = 20) -> dict[str, int]:
    """
    Scan due non-terminal async tasks (`queued`/`running` with `next_poll_at <= now`),
    acquire per-task lease, expire overdue tasks (refunding `reserved_cny`), or poll pinned upstream
    with exponential backoff (`15s -> 30s -> 60s -> 120s -> 300s`).
    """
    now = datetime.now(timezone.utc)
    owner = _worker_lease_owner()
    stats = {"scanned": 0, "polled": 0, "expired": 0, "settled": 0, "errors": 0}

    async with AsyncSessionLocal() as db:
        due_ids = list(
            (
                await db.execute(
                    select(GatewayTask.id)
                    .where(
                        GatewayTask.status.in_(["queued", "running"]),
                        or_(GatewayTask.next_poll_at.is_(None), GatewayTask.next_poll_at <= now),
                        or_(GatewayTask.lease_until.is_(None), GatewayTask.lease_until <= now),
                    )
                    .order_by(GatewayTask.next_poll_at.asc(), GatewayTask.id.asc())
                    .limit(batch_size)
                )
            )
            .scalars()
            .all()
        )

    stats["scanned"] = len(due_ids)
    for tid_pk in due_ids:
        async with AsyncSessionLocal() as db:
            lease_now = datetime.now(timezone.utc)
            lease_until = lease_now + timedelta(seconds=_LEASE_DURATION_SEC)
            lease_res = await db.execute(
                update(GatewayTask)
                .where(
                    GatewayTask.id == tid_pk,
                    GatewayTask.status.in_(["queued", "running"]),
                    or_(GatewayTask.lease_until.is_(None), GatewayTask.lease_until <= lease_now),
                )
                .values(lease_owner=owner, lease_until=lease_until)
                .execution_options(synchronize_session=False)
            )
            await db.commit()
            if (lease_res.rowcount or 0) != 1:
                continue

            task = await db.get(GatewayTask, tid_pk)
            if task is None or task.status in TERMINAL_TASK_STATUSES:
                continue

            try:
                exp_utc = _as_utc(task.expires_at)
                if exp_utc is not None and lease_now >= exp_utc:
                    settled = await settle_gateway_task_once(
                        db,
                        task,
                        "expired",
                        {},
                        error_msg="异步任务超过 TTL 已过期（后台巡检自动释放预扣）",
                    )
                    if settled:
                        stats["expired"] += 1
                        stats["settled"] += 1
                    continue

                await poll_gateway_task(db, task.task_id, is_admin=True, force_upstream=True)
                stats["polled"] += 1
                await db.refresh(task)
                if task.status in TERMINAL_TASK_STATUSES:
                    stats["settled"] += 1
                else:
                    attempts = max(1, int(task.poll_attempts or 1))
                    backoff = _RECONCILE_BACKOFF_SECS[min(attempts - 1, len(_RECONCILE_BACKOFF_SECS) - 1)]
                    task.next_poll_at = datetime.now(timezone.utc) + timedelta(seconds=backoff)
                    task.lease_owner = ""
                    task.lease_until = None
                    await db.commit()
            except Exception as exc:
                stats["errors"] += 1
                logger.warning("[OmniGate AsyncReconciler] Error reconciling task_id=%s: %s", task.task_id, exc)
                try:
                    await db.rollback()
                    await db.execute(
                        update(GatewayTask)
                        .where(GatewayTask.id == tid_pk)
                        .values(
                            lease_owner="",
                            lease_until=None,
                            next_poll_at=datetime.now(timezone.utc) + timedelta(seconds=30),
                        )
                        .execution_options(synchronize_session=False)
                    )
                    await db.commit()
                except Exception:
                    pass
    return stats


async def run_async_task_reconciler_loop(
    stop_event: asyncio.Event,
    *,
    interval_sec: int = 15,
) -> None:
    """Periodic background reconciler loop for unsettled async multimodal tasks."""
    step = max(5, int(interval_sec or 15))
    while not stop_event.is_set():
        try:
            await reconcile_due_async_tasks_once()
        except Exception as exc:
            logger.warning("[OmniGate AsyncReconciler] loop error: %s", exc)
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=step)
        except asyncio.TimeoutError:
            continue
