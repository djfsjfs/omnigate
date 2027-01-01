from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime, timezone
from typing import Any

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.http_client import get_http_client
from app.core.security import validate_upstream_base_url_async
from app.db.database import AsyncSessionLocal
from app.db.models import AlertWebhook

logger = logging.getLogger("omnigate.alerts")


def format_webhook_payload(
    channel_type: str,
    *,
    event: str,
    severity: str,
    title: str,
    detail: str,
) -> dict[str, Any]:
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    plain_text = f"[{severity.upper()}] OmniGate 告警 · {title}\n事件: {event}\n详情: {detail}\n时间: {ts}"

    if channel_type == "feishu":
        return {"msg_type": "text", "content": {"text": plain_text}}
    if channel_type == "dingtalk":
        return {
            "msgtype": "markdown",
            "markdown": {
                "title": f"OmniGate 告警：{title}",
                "text": f"### [{severity.upper()}] {title}\n- **事件**: `{event}`\n- **详情**: {detail}\n- **时间**: {ts}",
            },
        }
    if channel_type == "wecom":
        return {
            "msgtype": "markdown",
            "markdown": {
                "content": f"### [{severity.upper()}] OmniGate 告警 · {title}\n> 事件: `{event}`\n> 详情: {detail}\n> 时间: {ts}",
            },
        }
    return {
        "source": "omnigate",
        "event": event,
        "severity": severity,
        "title": title,
        "detail": detail,
        "timestamp": ts,
    }


class AlertDispatcher:
    """Webhook 实时告警派发器（内置防抖冷却，避免告警风暴）"""

    _MAX_IN_FLIGHT = 16

    def __init__(self) -> None:
        # (webhook_id, dedupe_key) -> last_sent_monotonic
        self._last_sent: dict[tuple[int, str], float] = {}
        self._enabled_count: int = 0
        self._bg_tasks: set[asyncio.Task[Any]] = set()

    def reset_cooldowns(self) -> None:
        self._last_sent.clear()

    def set_enabled_count(self, count: int) -> None:
        self._enabled_count = max(0, int(count))

    async def sync_enabled_count(self, db: AsyncSession) -> None:
        rows = (await db.execute(select(AlertWebhook.id).where(AlertWebhook.enabled.is_(True)))).scalars().all()
        self._enabled_count = len(rows)

    @staticmethod
    def _matches_event(hook: AlertWebhook, event: str) -> bool:
        if not hook.enabled or not hook.webhook_url.strip():
            return False
        if event == "budget_warn":
            return bool(hook.on_budget_warn)
        if event == "budget_exhausted":
            return bool(hook.on_budget_exhausted)
        if event == "circuit_open":
            return bool(hook.on_circuit_open)
        if event == "security_block":
            return bool(hook.on_security_block)
        return True

    async def send_single(
        self,
        hook: AlertWebhook,
        *,
        event: str,
        severity: str,
        title: str,
        detail: str,
    ) -> tuple[bool, str]:
        url = hook.webhook_url.strip()
        try:
            await validate_upstream_base_url_async(url, "custom_openai")
        except Exception as exc:
            return False, f"Webhook 地址被安全策略拦截: {exc}"
        payload = format_webhook_payload(
            hook.channel_type,
            event=event,
            severity=severity,
            title=title,
            detail=detail,
        )
        try:
            client = get_http_client()
            resp = await client.post(url, json=payload, timeout=httpx.Timeout(8.0))
            if resp.status_code >= 400:
                return False, f"HTTP {resp.status_code}: {resp.text[:160]}"
            # Feishu / DingTalk / WeCom return HTTP 200 with non-zero JSON business error codes
            if hook.channel_type in {"feishu", "dingtalk", "wecom"}:
                try:
                    body = resp.json()
                except ValueError:
                    body = None
                if isinstance(body, dict):
                    for key in ("errcode", "code", "StatusCode"):
                        val = body.get(key)
                        if isinstance(val, int) and val != 0:
                            err_msg = body.get("errmsg") or body.get("msg") or body.get("StatusMessage") or str(body)[:140]
                            return False, f"Webhook 业务报错 ({key}={val}): {err_msg}"
            return True, f"推送成功（HTTP {resp.status_code}）"
        except Exception as exc:
            return False, f"推送失败: {exc}"

    async def dispatch_event(
        self,
        *,
        event: str,
        dedupe_key: str,
        severity: str,
        title: str,
        detail: str,
        db: AsyncSession | None = None,
    ) -> int:
        async def _run(session: AsyncSession) -> int:
            hooks = (await session.execute(select(AlertWebhook).where(AlertWebhook.enabled.is_(True)))).scalars().all()
            if not hooks:
                return 0
            now = time.monotonic()
            if len(self._last_sent) > 1000:
                stale = [k for k, ts in list(self._last_sent.items()) if now - ts > 86400]
                for sk in stale:
                    self._last_sent.pop(sk, None)
                if len(self._last_sent) > 1000:
                    overflow = len(self._last_sent) - 1000
                    for sk, _ in sorted(self._last_sent.items(), key=lambda kv: kv[1])[:overflow]:
                        self._last_sent.pop(sk, None)

            from app.core.cluster import cluster_manager

            candidates: list[tuple[AlertWebhook, tuple[int, str], float | None, tuple[str, str] | None]] = []
            for hook in hooks:
                if not self._matches_event(hook, event):
                    continue
                cd = max(10, int(hook.cooldown_seconds or 300))
                ckey = (hook.id, f"{event}:{dedupe_key}")
                dist_lock: tuple[str, str] | None = None
                if cluster_manager.is_distributed:
                    lock_name = f"alert_cd:{hook.id}:{event}:{dedupe_key}"
                    tok = await cluster_manager.acquire_lock(lock_name, ttl_ms=cd * 1000)
                    if tok is None:
                        continue
                    dist_lock = (lock_name, tok)
                else:
                    last = self._last_sent.get(ckey)
                    if last is not None and (now - last) < cd:
                        continue
                # Reserve cooldown slot BEFORE awaiting network I/O to prevent concurrent alert storms
                prev_local = self._last_sent.get(ckey)
                self._last_sent[ckey] = now
                candidates.append((hook, ckey, prev_local, dist_lock))

            if not candidates:
                return 0

            # Fan out all eligible webhooks concurrently so one slow endpoint never blocks others
            results = await asyncio.gather(
                *(
                    self.send_single(hook, event=event, severity=severity, title=title, detail=detail)
                    for hook, _, _, _ in candidates
                ),
                return_exceptions=True,
            )
            sent_count = 0
            dirty = False
            ts_utc = datetime.now(timezone.utc)
            for (hook, ckey, prev_ts, dist_lock), res in zip(candidates, results):
                if isinstance(res, Exception):
                    if self._last_sent.get(ckey) == now:
                        if prev_ts is not None:
                            self._last_sent[ckey] = prev_ts
                        else:
                            self._last_sent.pop(ckey, None)
                    if dist_lock is not None:
                        await cluster_manager.release_lock(dist_lock[0], dist_lock[1])
                    logger.warning("[OmniGate Alert] Webhook %s exception: %s", hook.name, res)
                    continue
                ok, msg = res
                if ok:
                    hook.last_triggered_at = ts_utc
                    dirty = True
                    sent_count += 1
                else:
                    if self._last_sent.get(ckey) == now:
                        if prev_ts is not None:
                            self._last_sent[ckey] = prev_ts
                        else:
                            self._last_sent.pop(ckey, None)
                    if dist_lock is not None:
                        await cluster_manager.release_lock(dist_lock[0], dist_lock[1])
                    logger.warning("[OmniGate Alert] Webhook %s failed: %s", hook.name, msg)
            if dirty:
                await session.commit()
            return sent_count

        if db is not None:
            return await _run(db)
        async with AsyncSessionLocal() as session:
            return await _run(session)

    def fire_and_forget(
        self,
        *,
        event: str,
        dedupe_key: str,
        severity: str,
        title: str,
        detail: str,
    ) -> None:
        if self._enabled_count <= 0:
            return
        if len(self._bg_tasks) >= self._MAX_IN_FLIGHT:
            logger.debug("[OmniGate Alert] background queue saturated, dropping alert %s:%s", event, dedupe_key)
            return

        async def _safe_dispatch() -> None:
            try:
                await self.dispatch_event(
                    event=event,
                    dedupe_key=dedupe_key,
                    severity=severity,
                    title=title,
                    detail=detail,
                )
            except Exception as exc:
                logger.warning("[OmniGate Alert] background dispatch failed (%s:%s): %s", event, dedupe_key, exc)

        try:
            loop = asyncio.get_running_loop()
            task = loop.create_task(_safe_dispatch())
            self._bg_tasks.add(task)
            task.add_done_callback(self._bg_tasks.discard)
        except RuntimeError:
            pass


alert_dispatcher = AlertDispatcher()
