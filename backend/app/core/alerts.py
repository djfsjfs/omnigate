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

    def __init__(self) -> None:
        # (webhook_id, dedupe_key) -> last_sent_monotonic
        self._last_sent: dict[tuple[int, str], float] = {}
        self._enabled_count: int = 0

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
        payload = format_webhook_payload(
            hook.channel_type,
            event=event,
            severity=severity,
            title=title,
            detail=detail,
        )
        try:
            client = get_http_client()
            resp = await client.post(hook.webhook_url.strip(), json=payload, timeout=httpx.Timeout(8.0))
            if resp.status_code >= 400:
                return False, f"HTTP {resp.status_code}: {resp.text[:160]}"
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

            candidates: list[tuple[AlertWebhook, tuple[int, str]]] = []
            for hook in hooks:
                if not self._matches_event(hook, event):
                    continue
                cd = max(10, int(hook.cooldown_seconds or 300))
                ckey = (hook.id, f"{event}:{dedupe_key}")
                last = self._last_sent.get(ckey, 0.0)
                if now - last < cd:
                    continue
                candidates.append((hook, ckey))

            if not candidates:
                return 0

            # Fan out all eligible webhooks concurrently so one slow endpoint never blocks others
            results = await asyncio.gather(
                *(
                    self.send_single(hook, event=event, severity=severity, title=title, detail=detail)
                    for hook, _ in candidates
                ),
                return_exceptions=True,
            )
            sent_count = 0
            dirty = False
            ts_utc = datetime.now(timezone.utc)
            for (hook, ckey), res in zip(candidates, results):
                if isinstance(res, Exception):
                    logger.warning("[OmniGate Alert] Webhook %s exception: %s", hook.name, res)
                    continue
                ok, msg = res
                if ok:
                    self._last_sent[ckey] = now
                    hook.last_triggered_at = ts_utc
                    dirty = True
                    sent_count += 1
                else:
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
        try:
            loop = asyncio.get_running_loop()
            loop.create_task(
                self.dispatch_event(
                    event=event,
                    dedupe_key=dedupe_key,
                    severity=severity,
                    title=title,
                    detail=detail,
                )
            )
        except RuntimeError:
            pass


alert_dispatcher = AlertDispatcher()
