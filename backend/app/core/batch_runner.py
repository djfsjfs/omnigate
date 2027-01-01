from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import json
import logging
import math
from typing import Any

from sqlalchemy import and_, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.core.cluster import cluster_manager
from app.core.log_storage import log_storage
from app.core.plugin_engine import PluginBlockError, PluginContext, plugin_manager
from app.core.pricing import is_model_in_off_peak
from app.core.upstream import execute_non_stream_with_fallback
from app.db.database import AsyncSessionLocal
from app.db.models import BatchJob, Provider, ProviderModel, VirtualKey
from app.plugins import auth_quota_plugin

logger = logging.getLogger("omnigate.batch")


class BatchJobRunner:
    """Lightweight async worker runner for offline /v1/batches jobs with off-peak scheduling."""

    def __init__(self) -> None:
        self._tasks: dict[str, asyncio.Task[Any]] = {}
        self._active_jobs: set[str] = set()
        self._cancelled: set[str] = set()

    def schedule(self, batch_id: str) -> None:
        if batch_id in self._active_jobs or (batch_id in self._tasks and not self._tasks[batch_id].done()):
            return
        try:
            task = asyncio.get_running_loop().create_task(self.run_job(batch_id))
            self._tasks[batch_id] = task
            task.add_done_callback(lambda _t, bid=batch_id: self._tasks.pop(bid, None))
        except RuntimeError:
            pass

    def is_running(self, batch_id: str) -> bool:
        if batch_id in self._active_jobs:
            return True
        t = self._tasks.get(batch_id)
        return t is not None and not t.done()

    def mark_cancelled(self, batch_id: str) -> None:
        self._cancelled.add(batch_id)

    async def _is_off_peak_now(self, db: AsyncSession, model_name: str) -> bool:
        from sqlalchemy.orm import selectinload
        from app.core.providers import provider_registry

        rows = (
            await db.execute(
                select(ProviderModel)
                .join(Provider, ProviderModel.provider_id == Provider.id)
                .options(selectinload(ProviderModel.provider).selectinload(Provider.api_keys))
                .where(
                    Provider.enabled.is_(True),
                    ProviderModel.model_name == model_name,
                    ProviderModel.enabled.is_(True),
                )
                .order_by(ProviderModel.priority, ProviderModel.id)
            )
        ).scalars().all()
        if not rows:
            return True

        real_ready: list[ProviderModel] = []
        mock_ready: list[ProviderModel] = []
        for row in rows:
            prov = row.provider
            adapter = provider_registry.get(prov.adapter_type)
            if prov.adapter_type == "mock":
                mock_ready.append(row)
                continue
            if not adapter.preset.requires_api_key or any(
                k.enabled and adapter.is_key_ready(prov, k) for k in (prov.api_keys or [])
            ):
                real_ready.append(row)

        effective = real_ready or mock_ready or list(rows)
        pm = effective[0]
        if not bool(getattr(pm, "off_peak_enabled", False)):
            # No off-peak schedule enabled on model -> eligible immediately
            return True
        return bool(is_model_in_off_peak(pm))

    async def resume_paused_peak_jobs(self) -> int:
        """Auto-resume paused_peak batch jobs once their target model enters its off-peak window."""
        resumed = 0
        async with AsyncSessionLocal() as db:
            rows = (
                await db.execute(select(BatchJob).where(BatchJob.status == "paused_peak"))
            ).scalars().all()
            for job in rows:
                if await self._is_off_peak_now(db, job.model_name):
                    self.schedule(job.batch_id)
                    resumed += 1
        return resumed

    async def reap_stale_leased_jobs(self, *, own_node_only: bool = False) -> int:
        """Recover crashed/orphaned running BatchJobs without killing active jobs on peer cluster nodes."""
        lease_timeout = max(30, int(settings.omnigate_batch_lease_timeout_sec or 120))
        now = datetime.now(timezone.utc)
        cutoff = now - timedelta(seconds=lease_timeout)
        stale_cond = or_(
            BatchJob.heartbeat_at.is_(None),
            BatchJob.heartbeat_at < cutoff,
        )
        if own_node_only:
            # On startup / periodic node recovery: reap stale-heartbeat jobs from any dead node AND
            # orphaned jobs belonging to this node (or legacy empty worker_id), while NEVER killing
            # healthy peer-node jobs or jobs actively executing in self._active_jobs.
            reap_scope = or_(
                stale_cond,
                BatchJob.worker_id == "",
                BatchJob.worker_id == cluster_manager.node_id,
            )
            where_cond = and_(BatchJob.status == "running", reap_scope)
            if self._active_jobs:
                where_cond = and_(where_cond, ~BatchJob.batch_id.in_(list(self._active_jobs)))
        else:
            where_cond = and_(BatchJob.status == "running", stale_cond)
            if self._active_jobs:
                where_cond = and_(where_cond, ~BatchJob.batch_id.in_(list(self._active_jobs)))
        async with AsyncSessionLocal() as db:
            res = await db.execute(
                update(BatchJob)
                .where(where_cond)
                .values(
                    status="failed",
                    error_message="执行节点重启或租约心跳超时导致任务中断，请重新提交批量任务",
                    finished_at=now,
                )
            )
            await db.commit()
            return int(res.rowcount or 0)

    async def run_job(self, batch_id: str) -> dict[str, Any]:
        if batch_id in self._active_jobs:
            return {"ok": False, "error": "already_running"}
        self._active_jobs.add(batch_id)
        try:
            return await self._run_job_inner(batch_id)
        except Exception as exc:
            logger.exception("[OmniGate Batch] unexpected failure on %s", batch_id)
            async with AsyncSessionLocal() as db:
                job = (await db.execute(select(BatchJob).where(BatchJob.batch_id == batch_id))).scalar_one_or_none()
                if job is not None and job.status not in {"completed", "cancelled"}:
                    job.status = "failed"
                    job.error_message = f"任务执行异常：{str(exc)[:300]}"
                    job.finished_at = datetime.now(timezone.utc)
                    await db.commit()
            return {"ok": False, "error": str(exc)[:300]}
        finally:
            self._active_jobs.discard(batch_id)
            self._cancelled.discard(batch_id)

    async def _run_job_inner(self, batch_id: str) -> dict[str, Any]:
        async with AsyncSessionLocal() as db:
            job = (await db.execute(select(BatchJob).where(BatchJob.batch_id == batch_id))).scalar_one_or_none()
            if job is None:
                return {"ok": False, "error": "batch_not_found"}
            if job.status in {"running", "completed", "cancelled"}:
                return {"ok": True, "status": job.status}
            if batch_id in self._cancelled:
                job.status = "cancelled"
                job.finished_at = datetime.now(timezone.utc)
                await db.commit()
                return {"ok": True, "status": "cancelled"}

            if job.off_peak_only and not await self._is_off_peak_now(db, job.model_name):
                job.status = "paused_peak"
                job.error_message = "当前非模型低谷折扣时段，任务已暂停并等待低谷窗口自动执行"
                await db.commit()
                return {"ok": True, "status": "paused_peak"}

            vk = await db.get(VirtualKey, job.app_id)
            if vk is None or not vk.active:
                job.status = "failed"
                job.error_message = "关联应用不存在或已停用"
                job.finished_at = datetime.now(timezone.utc)
                await db.commit()
                return {"ok": False, "status": "failed"}

            items = await log_storage.load_batch_input(job)
            if not isinstance(items, list) or not items:
                job.status = "failed"
                job.error_message = "批量输入条目为空或格式不合法"
                job.finished_at = datetime.now(timezone.utc)
                await db.commit()
                return {"ok": False, "status": "failed"}

            # Atomically claim the job with worker lease so multi-node deployments never double-run or kill peers
            now_utc = datetime.now(timezone.utc)
            claim = await db.execute(
                update(BatchJob)
                .where(BatchJob.batch_id == batch_id, BatchJob.status.in_(["queued", "paused_peak", "failed"]))
                .values(
                    status="running",
                    error_message="",
                    total_items=len(items),
                    worker_id=cluster_manager.node_id,
                    heartbeat_at=now_utc,
                )
            )
            await db.commit()
            if (claim.rowcount or 0) != 1:
                return {"ok": True, "status": "running"}

            app_key_val = vk.key_value
            model_name = job.model_name
            # Do not treat VirtualKey.name (set on /v1/batches) as an end-user identity
            raw_owner = (job.created_by or "").strip()
            job_owner = "" if (not raw_owner or raw_owner == (job.app_name or "").strip()) else raw_owner
            concurrency = max(1, min(8, int(job.concurrency or 2)))

        sem = asyncio.Semaphore(concurrency)
        results: list[dict[str, Any]] = [{} for _ in range(len(items))]
        completed = 0
        failed = 0
        total_tokens = 0
        total_cost = 0.0

        async def _run_one(idx: int, item: Any) -> None:
            nonlocal completed, failed, total_tokens, total_cost
            async with sem:
                if not isinstance(item, dict):
                    failed += 1
                    results[idx] = {"custom_id": f"row-{idx + 1}", "status": "error", "error": "条目格式不合法（须为 JSON 对象）"}
                    return
                custom_id = str(item.get("custom_id") or f"row-{idx + 1}")
                if batch_id in self._cancelled:
                    results[idx] = {"custom_id": custom_id, "status": "cancelled"}
                    return
                raw_msgs = item.get("messages")
                if isinstance(raw_msgs, list) and raw_msgs:
                    messages = [
                        {"role": str(m.get("role") or "user"), "content": m.get("content", "")}
                        for m in raw_msgs
                        if isinstance(m, dict)
                    ]
                    if not messages:
                        failed += 1
                        results[idx] = {"custom_id": custom_id, "status": "error", "error": "messages 列表缺少合法消息对象"}
                        return
                else:
                    prompt_txt = str(item.get("prompt") or "")
                    messages = [{"role": "user", "content": prompt_txt}]
                temp_val = item.get("temperature")
                if temp_val is not None:
                    try:
                        temp_f = float(temp_val)
                        temp_val = temp_f if (math.isfinite(temp_f) and 0.0 <= temp_f <= 2.0) else None
                    except (TypeError, ValueError):
                        temp_val = None
                max_tok_val = item.get("max_tokens")
                if max_tok_val is not None:
                    try:
                        mt = int(max_tok_val)
                        max_tok_val = mt if mt >= 1 else None
                    except (TypeError, ValueError):
                        max_tok_val = None
                async with AsyncSessionLocal() as item_db:
                    ctx = PluginContext(
                        api_key=app_key_val,
                        logical_model=model_name,
                        messages=messages,
                        stream=False,
                        temperature=temp_val,
                        max_tokens=max_tok_val,
                        caller_user=job_owner,
                        extra_params={"_batch_id": batch_id, "_is_batch": True},
                        internal_trusted=True,
                        db=item_db,
                    )
                    ctx.add_tag("batch")
                    try:
                        await plugin_manager.run_before_request(ctx)
                        await execute_non_stream_with_fallback(ctx)
                        await plugin_manager.run_after_response(ctx)
                        completed += 1
                        tok = int(ctx.prompt_tokens or 0) + int(ctx.completion_tokens or 0)
                        total_tokens += tok
                        total_cost += float(ctx.cost_cny or 0.0)
                        results[idx] = {
                            "custom_id": custom_id,
                            "status": "ok",
                            "status_code": ctx.status_code,
                            "content": ctx.response_text,
                            "prompt_tokens": ctx.prompt_tokens,
                            "completion_tokens": ctx.completion_tokens,
                            "cost_cny": round(ctx.cost_cny, 6),
                        }
                    except (PluginBlockError, Exception) as exc:
                        failed += 1
                        ctx.status_code = getattr(exc, "status_code", 500) or 500
                        try:
                            await plugin_manager.run_on_error(ctx, exc)
                        except Exception:
                            pass
                        if not ctx._after_response_dispatched:
                            try:
                                await plugin_manager.run_after_response(ctx)
                            except Exception:
                                pass
                        results[idx] = {
                            "custom_id": custom_id,
                            "status": "error",
                            "error": str(exc)[:300],
                        }
                    finally:
                        auth_quota_plugin.release_for_ctx(ctx)

        hb_stop = asyncio.Event()

        async def _heartbeat_loop() -> None:
            while not hb_stop.is_set():
                try:
                    await asyncio.wait_for(hb_stop.wait(), timeout=20.0)
                    break
                except asyncio.TimeoutError:
                    try:
                        async with AsyncSessionLocal() as hb_db:
                            await hb_db.execute(
                                update(BatchJob)
                                .where(BatchJob.batch_id == batch_id, BatchJob.status == "running")
                                .values(heartbeat_at=datetime.now(timezone.utc))
                            )
                            await hb_db.commit()
                    except Exception:
                        pass

        hb_task = asyncio.create_task(_heartbeat_loop())
        try:
            await asyncio.gather(*[_run_one(i, it) for i, it in enumerate(items)])

            async with AsyncSessionLocal() as db:
                job = (await db.execute(select(BatchJob).where(BatchJob.batch_id == batch_id))).scalar_one_or_none()
                if job is not None:
                    job.completed_items = completed
                    job.failed_items = failed
                    job.total_tokens = total_tokens
                    job.total_cost_cny = round(total_cost, 6)
                    blob_res = await log_storage.write_batch_results(batch_id, results)
                    job.results_json = blob_res.inline_json
                    job.results_uri = blob_res.uri
                    if batch_id in self._cancelled or job.status == "cancelled":
                        job.status = "cancelled"
                    elif completed == 0 and failed > 0:
                        job.status = "failed"
                        job.error_message = f"批量任务全部 {failed} 条执行失败"
                    else:
                        job.status = "completed"
                    job.finished_at = datetime.now(timezone.utc)
                    await db.commit()
        finally:
            hb_stop.set()
            hb_task.cancel()
            try:
                await hb_task
            except asyncio.CancelledError:
                pass
            self._cancelled.discard(batch_id)
        return {"ok": True, "completed": completed, "failed": failed}


def serialize_batch_job(job: BatchJob, *, include_results: bool = False) -> dict[str, Any]:
    out: dict[str, Any] = {
        "id": job.id,
        "batch_id": job.batch_id,
        "name": job.name or job.batch_id,
        "app_id": job.app_id,
        "app_name": job.app_name,
        "model_name": job.model_name,
        "status": job.status,
        "off_peak_only": job.off_peak_only,
        "concurrency": job.concurrency,
        "total_items": job.total_items,
        "completed_items": job.completed_items,
        "failed_items": job.failed_items,
        "total_tokens": job.total_tokens,
        "total_cost_cny": round(float(job.total_cost_cny or 0.0), 6),
        "error_message": job.error_message,
        "input_uri": getattr(job, "input_uri", "") or "",
        "results_uri": getattr(job, "results_uri", "") or "",
        "created_by": job.created_by,
        "created_at": job.created_at.isoformat() if job.created_at else None,
        "finished_at": job.finished_at.isoformat() if job.finished_at else None,
    }
    if include_results:
        try:
            out["results"] = json.loads(job.results_json or "[]")
        except json.JSONDecodeError:
            out["results"] = []
    return out


async def serialize_batch_job_async(job: BatchJob, *, include_results: bool = False) -> dict[str, Any]:
    out = serialize_batch_job(job, include_results=False)
    if include_results:
        out["results"] = await log_storage.load_batch_results(job)
    return out


batch_runner = BatchJobRunner()
