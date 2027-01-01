from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
import html
import ipaddress
import json
import logging
import re
import smtplib
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.config import settings
from app.core.security import decrypt_secret, encrypt_secret
from app.db.database import AsyncSessionLocal
from app.db.models import (
    AdminAuditLog,
    AdminUser,
    InAppNotification,
    ProviderModel,
    SystemSetting,
    VirtualKey,
)

logger = logging.getLogger("omnigate.sunset")

SMTP_SETTING_KEY = "smtp_config"
_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def _as_utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _format_local_dt(dt: datetime | None) -> str:
    utc_dt = _as_utc(dt)
    if utc_dt is None:
        return ""
    offset_h = int(settings.omnigate_timezone_offset_hours)
    local_dt = utc_dt + timedelta(hours=offset_h)
    return f"{local_dt.strftime('%Y-%m-%d %H:%M')} (UTC{offset_h:+d})"


def _format_remaining(delta: timedelta) -> str:
    total_sec = int(delta.total_seconds())
    if total_sec <= 0:
        return "已到达下线时间"
    hours = total_sec // 3600
    mins = (total_sec % 3600) // 60
    if hours >= 24:
        days = hours // 24
        rem_h = hours % 24
        return f"{days} 天 {rem_h} 小时" if rem_h else f"{days} 天"
    if hours >= 1:
        return f"{hours} 小时 {mins} 分钟" if mins else f"{hours} 小时"
    return f"{max(1, mins)} 分钟"


def _parse_email_list(raw: str | list[str] | None) -> list[str]:
    if not raw:
        return []
    items = raw if isinstance(raw, list) else re.split(r"[,;\n\s]+", str(raw))
    out: list[str] = []
    seen: set[str] = set()
    for it in items:
        addr = it.strip().lower()
        if addr and _EMAIL_RE.match(addr) and addr not in seen:
            seen.add(addr)
            out.append(addr)
    return out


async def load_smtp_config(db: AsyncSession, *, mask_password: bool = False) -> dict[str, Any]:
    """Load SMTP config from DB SystemSetting with .env fallback."""
    cfg: dict[str, Any] = {
        "enabled": bool(settings.omnigate_smtp_host.strip()),
        "host": settings.omnigate_smtp_host.strip(),
        "port": int(settings.omnigate_smtp_port or 587),
        "username": settings.omnigate_smtp_username.strip(),
        "password": settings.omnigate_smtp_password,
        "from_email": settings.omnigate_smtp_from.strip() or settings.omnigate_smtp_username.strip(),
        "use_tls": bool(settings.omnigate_smtp_use_tls),
        "use_ssl": bool(settings.omnigate_smtp_use_ssl),
        "extra_recipients": settings.omnigate_smtp_default_to.strip(),
    }
    row = await db.get(SystemSetting, SMTP_SETTING_KEY)
    if row and row.value_json:
        try:
            saved = json.loads(row.value_json)
            if isinstance(saved, dict):
                for key in ("enabled", "host", "port", "username", "from_email", "use_tls", "use_ssl", "extra_recipients"):
                    if key in saved and saved[key] is not None:
                        cfg[key] = saved[key]
                if saved.get("password_enc"):
                    cfg["password"] = decrypt_secret(str(saved["password_enc"]))
        except json.JSONDecodeError:
            pass

    cfg["configured"] = bool(cfg["enabled"] and str(cfg["host"]).strip())
    if mask_password:
        has_pwd = bool(cfg.get("password"))
        cfg["has_password"] = has_pwd
        cfg["password"] = ""
    return cfg


def _validate_smtp_host_ssrf(host: str) -> None:
    import socket
    from fastapi import HTTPException
    from app.config import settings as _app_settings

    h = host.strip().lower().strip("[]").rstrip(".")
    if not h:
        return
    from app.core.security import _BLOCKED_METADATA_HOSTS

    blocked_hosts = set(_BLOCKED_METADATA_HOSTS) | {"localhost"}
    if h in blocked_hosts or h.endswith(".localhost"):
        raise HTTPException(status_code=400, detail="安全策略拦截：禁止将本机或云元数据地址配置为 SMTP 服务器")

    def _check_ip(ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address, source_label: str) -> None:
        if isinstance(ip_obj, ipaddress.IPv6Address) and ip_obj.ipv4_mapped is not None:
            ip_obj = ip_obj.ipv4_mapped
        if (
            str(ip_obj).lower() in blocked_hosts
            or ip_obj.is_loopback
            or ip_obj.is_link_local
            or ip_obj.is_unspecified
            or ip_obj.is_multicast
        ):
            raise HTTPException(status_code=400, detail=f"安全策略拦截：禁止将回环/链路本地/元数据地址 ({source_label}) 配置为 SMTP 服务器")
        if not _app_settings.omnigate_allow_private_upstream_urls:
            if ip_obj.is_private or ip_obj.is_reserved or not ip_obj.is_global:
                raise HTTPException(status_code=400, detail=f"安全策略拦截：禁止将内网/保留地址 ({source_label}) 配置为 SMTP 服务器")

    ip = None
    try:
        ip = ipaddress.ip_address(h)
    except ValueError:
        try:
            ip = ipaddress.IPv4Address(socket.inet_aton(h))
        except OSError:
            ip = None
    if ip is not None:
        _check_ip(ip, host)
        return
    _fake_ip_net = ipaddress.ip_network("198.18.0.0/15")
    try:
        infos = socket.getaddrinfo(h, None)
    except OSError:
        infos = []
    for info in infos:
        try:
            rip = ipaddress.ip_address(info[4][0])
        except ValueError:
            continue
        if isinstance(rip, ipaddress.IPv6Address) and rip.ipv4_mapped is not None:
            rip = rip.ipv4_mapped
        if isinstance(rip, ipaddress.IPv4Address) and rip in _fake_ip_net:
            continue
        _check_ip(rip, f"{host} -> {rip}")


async def save_smtp_config(db: AsyncSession, payload: dict[str, Any]) -> dict[str, Any]:
    from fastapi import HTTPException

    current = await load_smtp_config(db, mask_password=False)
    host = str(payload.get("host", current["host"]) or "").strip()
    old_host = str(current.get("host") or "").strip()
    new_pwd = payload.get("password")
    if new_pwd is not None and str(new_pwd).strip() != "":
        final_pwd = str(new_pwd)
    elif host.lower() != old_host.lower():
        # B17: Clear stored SMTP password when switching host without explicitly providing a new password
        final_pwd = ""
    else:
        final_pwd = str(current.get("password") or "")
    username = str(payload.get("username", current["username"]) or "").strip()
    from_email = str(payload.get("from_email", current["from_email"]) or "").strip()
    for field_name, val in (("host", host), ("username", username), ("from_email", from_email)):
        if "\r" in val or "\n" in val:
            raise HTTPException(status_code=400, detail=f"SMTP 参数 {field_name} 包含非法换行符")
    await asyncio.to_thread(_validate_smtp_host_ssrf, host)
    port = int(payload.get("port", current["port"]) or 587)
    if port < 1 or port > 65535:
        raise HTTPException(status_code=400, detail="SMTP 端口必须在 1 ~ 65535 之间")
    stored = {
        "enabled": bool(payload.get("enabled", current["enabled"])),
        "host": host,
        "port": port,
        "username": username,
        "password_enc": encrypt_secret(final_pwd) if final_pwd else "",
        "from_email": from_email,
        "use_tls": bool(payload.get("use_tls", current["use_tls"])),
        "use_ssl": bool(payload.get("use_ssl", current["use_ssl"])),
        "extra_recipients": str(payload.get("extra_recipients", current["extra_recipients"]) or "").strip(),
    }
    row = await db.get(SystemSetting, SMTP_SETTING_KEY)
    if row is None:
        db.add(SystemSetting(key=SMTP_SETTING_KEY, value_json=json.dumps(stored, ensure_ascii=False)))
    else:
        row.value_json = json.dumps(stored, ensure_ascii=False)
    await db.commit()
    return await load_smtp_config(db, mask_password=True)


async def collect_all_recipient_emails(db: AsyncSession, extra_raw: str = "") -> list[str]:
    """Gather deduplicated emails from all active apps (owner_email), active console users, and configured extras."""
    raw_list: list[str] = []
    vk_emails = (
        await db.execute(select(VirtualKey.owner_email).where(VirtualKey.active.is_(True)))
    ).scalars().all()
    raw_list.extend(e for e in vk_emails if e)

    user_emails = (
        await db.execute(select(AdminUser.email).where(AdminUser.active.is_(True)))
    ).scalars().all()
    raw_list.extend(e for e in user_emails if e)

    if extra_raw:
        raw_list.extend(_parse_email_list(extra_raw))
    if settings.omnigate_smtp_default_to:
        raw_list.extend(_parse_email_list(settings.omnigate_smtp_default_to))

    return _parse_email_list(raw_list)


def _send_smtp_sync(
    cfg: dict[str, Any],
    recipients: list[str],
    subject: str,
    text_body: str,
    html_body: str,
) -> tuple[bool, str]:
    host = str(cfg.get("host") or "").strip()
    try:
        _validate_smtp_host_ssrf(host)
    except Exception as exc:
        return False, f"SMTP 安全校验失败：{getattr(exc, 'detail', exc)}"
    port = int(cfg.get("port") or 587)
    username = str(cfg.get("username") or "").strip()
    password = str(cfg.get("password") or "")
    from_email = str(cfg.get("from_email") or username or f"noreply@{host}").strip()
    use_ssl = bool(cfg.get("use_ssl", False))
    use_tls = bool(cfg.get("use_tls", True))

    clean_subject = str(subject or "").replace("\r", " ").replace("\n", " ").strip()
    msg = EmailMessage()
    msg["Subject"] = clean_subject
    msg["From"] = from_email
    # Protect recipient privacy in bulk mailings by using Bcc when multiple recipients exist
    if len(recipients) > 1:
        msg["To"] = from_email
        msg["Bcc"] = ", ".join(recipients)
    else:
        msg["To"] = ", ".join(recipients)
    msg.set_content(text_body)
    msg.add_alternative(html_body, subtype="html")

    try:
        if use_ssl:
            with smtplib.SMTP_SSL(host, port, timeout=15) as server:
                if username:
                    server.login(username, password)
                server.send_message(msg)
        else:
            with smtplib.SMTP(host, port, timeout=15) as server:
                server.ehlo()
                if use_tls:
                    server.starttls()
                    server.ehlo()
                if username:
                    server.login(username, password)
                server.send_message(msg)
        return True, f"已向 {len(recipients)} 个邮箱发送通知"
    except Exception as exc:
        logger.warning("[OmniGate SunsetEmail] SMTP send failed: %s", exc)
        return False, f"SMTP 发送失败：{exc}"


async def send_email_via_smtp(
    db: AsyncSession,
    recipients: list[str],
    subject: str,
    text_body: str,
    html_body: str,
) -> tuple[bool, str]:
    cfg = await load_smtp_config(db, mask_password=False)
    if not cfg.get("configured"):
        return False, "SMTP 未配置或未启用（已跳过邮件发送）"
    valid_to = _parse_email_list(recipients)
    if not valid_to:
        return False, "未找到有效收件人邮箱（请在应用负责人邮箱、成员邮箱或 SMTP 抄送列表中配置）"
    return await asyncio.to_thread(_send_smtp_sync, cfg, valid_to, subject, text_body, html_body)


def _build_sunset_message(
    pm: ProviderModel,
    *,
    phase: str,
    now: datetime,
) -> tuple[str, str, str, str]:
    """Return (level, title, plain_content, html_content) for a model sunset notice."""
    provider_name = pm.provider.name if getattr(pm, "provider", None) else f"Provider#{pm.provider_id}"
    sunset_utc = _as_utc(pm.sunset_at)
    sunset_str = _format_local_dt(sunset_utc)
    remaining_str = _format_remaining(sunset_utc - now) if sunset_utc else ""
    replacement = (getattr(pm, "sunset_replacement_model", "") or "").strip()
    note = (getattr(pm, "sunset_note", "") or "").strip()

    if phase == "sunset":
        level = "critical"
        title = f"模型「{pm.model_name}」已到达下线时间并自动停用"
        headline = f"模型 {pm.model_name}（供应商：{provider_name}）已于 {sunset_str} 到达计划下线时间，网关已自动停用该模型路由。"
    elif sunset_utc is not None and sunset_utc <= now:
        level = "critical"
        title = f"模型下线提醒：「{pm.model_name}」已到达计划下线时间"
        headline = f"模型 {pm.model_name}（供应商：{provider_name}）已于 {sunset_str} 到达计划下线时间（未开启自动停用），请相关业务应用尽快完成迁移。"
    else:
        level = "warning"
        title = f"模型下线预警：「{pm.model_name}」将于 {remaining_str} 后下线"
        headline = f"模型 {pm.model_name}（供应商：{provider_name}）计划于 {sunset_str} 下线（距下线剩余约 {remaining_str}），请相关业务应用尽快完成切换。"

    lines = [headline]
    if replacement:
        lines.append(f"推荐替代模型：{replacement}")
    if note:
        lines.append(f"迁移说明：{note}")
    lines.append("—— OmniGate AI 模型代理网关")
    plain_content = "\n".join(lines)

    rep_html = f"<p><strong>推荐替代模型：</strong><code>{html.escape(replacement)}</code></p>" if replacement else ""
    note_html = f"<p><strong>迁移说明：</strong>{html.escape(note)}</p>" if note else ""
    accent = "#e11d48" if level == "critical" else "#d97706"
    html_content = f"""
    <div style="font-family: -apple-system, BlinkMacSystemFont, 'PingFang SC', sans-serif; max-width: 580px; margin: 0 auto; border: 1px solid #e2e8f0; border-radius: 12px; overflow: hidden;">
      <div style="background: {accent}; color: #fff; padding: 14px 20px; font-weight: 600; font-size: 15px;">
        {html.escape(title)}
      </div>
      <div style="padding: 18px 20px; color: #0f172a; font-size: 13px; line-height: 1.7;">
        <p>{html.escape(headline)}</p>
        {rep_html}
        {note_html}
        <hr style="border: none; border-top: 1px solid #e2e8f0; margin: 16px 0;" />
        <p style="color: #64748b; font-size: 12px; margin: 0;">此通知由 OmniGate AI 模型代理网关自动发出。</p>
      </div>
    </div>
    """
    return level, title, plain_content, html_content


async def dispatch_model_sunset_notification(
    db: AsyncSession,
    pm: ProviderModel,
    *,
    phase: str = "upcoming",
    now: datetime | None = None,
) -> dict[str, Any]:
    cur = _as_utc(now) or datetime.now(timezone.utc)
    channels = (getattr(pm, "sunset_notify_channels", None) or "both").strip().lower()
    if channels not in {"both", "in_app", "email"}:
        channels = "both"

    level, title, plain_content, html_content = _build_sunset_message(pm, phase=phase, now=cur)
    in_app_created = False
    notification_id: int | None = None
    email_ok = False
    email_detail = "当前策略未开启邮件渠道"
    recipients: list[str] = []

    if channels in {"both", "in_app"}:
        notif = InAppNotification(
            title=title,
            content=plain_content,
            level=level,
            category="model_sunset",
            related_model=pm.model_name,
            recipient_username="*",
        )
        db.add(notif)
        await db.flush()
        notification_id = notif.id
        in_app_created = True

    if channels in {"both", "email"}:
        smtp_cfg = await load_smtp_config(db, mask_password=False)
        recipients = await collect_all_recipient_emails(db, str(smtp_cfg.get("extra_recipients") or ""))
        email_ok, email_detail = await send_email_via_smtp(
            db,
            recipients,
            subject=f"[OmniGate] {title}",
            text_body=plain_content,
            html_body=html_content,
        )

    smtp_unconfigured = ("未配置或未启用" in email_detail) or ("未开启" in email_detail) or ("未找到有效收件人邮箱" in email_detail)
    delivered = (
        (channels == "in_app" and in_app_created)
        or (channels == "email" and (email_ok or not recipients or smtp_unconfigured))
        or (channels == "both" and in_app_created and (email_ok or not recipients or smtp_unconfigured))
    )

    # Deduplicate in-app notices across retries using `cur` (not wall clock) and suppress duplicate audit spam on failed retries
    is_duplicate_retry = False
    if channels == "both" and phase == "upcoming" and not delivered and notification_id is not None:
        notice_h = max(1, int(getattr(pm, "sunset_notice_hours", 24) or 24))
        dedupe_since = cur - timedelta(hours=max(notice_h, 24))
        existing_dup = (
            await db.execute(
                select(InAppNotification).where(
                    InAppNotification.category == "model_sunset",
                    InAppNotification.related_model == pm.model_name,
                    InAppNotification.level == level,
                    InAppNotification.created_at >= dedupe_since,
                    InAppNotification.id != notification_id,
                ).limit(1)
            )
        ).scalar_one_or_none()
        if existing_dup is not None:
            is_duplicate_retry = True
            notif_obj = await db.get(InAppNotification, notification_id)
            if notif_obj is not None:
                await db.delete(notif_obj)
            in_app_created = False
            notification_id = existing_dup.id

    if phase == "upcoming" and delivered:
        pm.sunset_notified_at = cur
        _SUNSET_RETRY_BACKOFF.pop(pm.id, None)

    if not is_duplicate_retry:
        db.add(
            AdminAuditLog(
                actor_username="system",
                actor_role="scheduler",
                action="model.sunset_notify" if phase == "upcoming" else "model.sunset_disable",
                resource_type="model",
                resource_name=pm.model_name,
                detail=f"channels={channels}, in_app={in_app_created}, email={email_ok} ({len(recipients)}人): {email_detail}"[:500],
                client_ip="",
            )
        )
    await db.commit()

    return {
        "model_id": pm.id,
        "model_name": pm.model_name,
        "phase": phase,
        "channels": channels,
        "in_app_created": in_app_created,
        "notification_id": notification_id,
        "email_sent": email_ok,
        "email_recipients": recipients,
        "email_detail": email_detail,
        "title": title,
        "delivered": delivered,
    }


_SUNSET_RETRY_BACKOFF: dict[int, tuple[int, float]] = {}  # model_id -> (attempts, next_retry_mono)
_SUNSET_BACKOFF_SECS = (300.0, 900.0, 3600.0, 21600.0)


async def check_and_dispatch_model_sunsets(
    db: AsyncSession,
    *,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Scan all enabled models with sunset_at and dispatch due advance warnings & auto-disables."""
    import time as _time
    from app.db.models import Provider

    cur = _as_utc(now) or datetime.now(timezone.utc)
    rows = (
        await db.execute(
            select(ProviderModel)
            .join(Provider, ProviderModel.provider_id == Provider.id)
            .options(selectinload(ProviderModel.provider))
            .where(
                Provider.enabled.is_(True),
                ProviderModel.enabled.is_(True),
                ProviderModel.sunset_at.is_not(None),
            )
        )
    ).scalars().all()

    notified: list[dict[str, Any]] = []
    disabled: list[dict[str, Any]] = []
    now_mono = _time.monotonic()

    for pm in rows:
        sunset_utc = _as_utc(pm.sunset_at)
        if sunset_utc is None:
            continue
        notice_h = max(1, int(getattr(pm, "sunset_notice_hours", 24) or 24))
        trigger_at = sunset_utc - timedelta(hours=notice_h)

        # 1. Auto-disable if sunset time has arrived and auto_disable is checked
        if getattr(pm, "sunset_auto_disable", False) and cur >= sunset_utc:
            pm.enabled = False
            res = await dispatch_model_sunset_notification(db, pm, phase="sunset", now=cur)
            _SUNSET_RETRY_BACKOFF.pop(pm.id, None)
            disabled.append(res)
            continue

        # 2. Send advance warning once we enter [sunset_at - notice_hours, sunset_at)
        if pm.sunset_notified_at is None and cur >= trigger_at:
            if now is None:
                retry_info = _SUNSET_RETRY_BACKOFF.get(pm.id)
                if retry_info is not None and now_mono < retry_info[1]:
                    continue
            res = await dispatch_model_sunset_notification(db, pm, phase="upcoming", now=cur)
            notified.append(res)
            if now is None and not res.get("delivered"):
                attempts = (_SUNSET_RETRY_BACKOFF.get(pm.id, (0, 0.0))[0]) + 1
                delay = _SUNSET_BACKOFF_SECS[min(attempts - 1, len(_SUNSET_BACKOFF_SECS) - 1)]
                _SUNSET_RETRY_BACKOFF[pm.id] = (attempts, now_mono + delay)

    if disabled:
        from app.plugins import response_cache_plugin, semantic_cache_plugin

        try:
            await response_cache_plugin.clear_async()
        except Exception:
            response_cache_plugin.clear()
        semantic_cache_plugin.clear()

    return {
        "checked_at": cur.isoformat(),
        "scanned_models": len(rows),
        "notified": notified,
        "disabled": disabled,
    }


async def run_sunset_scheduler_loop(stop_event: asyncio.Event) -> None:
    from app.core.batch_runner import batch_runner
    from app.core.cluster import cluster_manager
    from app.core.finops_reports import check_and_dispatch_finops_reports

    interval = max(10, int(settings.omnigate_sunset_poll_seconds or 60))
    while not stop_event.is_set():
        try:
            should_run = True
            if cluster_manager.is_distributed:
                # Distributed leader lock: only one node runs scheduled scans per interval
                lock_ttl = max(8000, (interval - 2) * 1000)
                tok = await cluster_manager.acquire_lock("scheduler:sunset_finops", ttl_ms=lock_ttl)
                should_run = tok is not None
            if should_run:
                async with AsyncSessionLocal() as db:
                    await check_and_dispatch_model_sunsets(db)
                    await check_and_dispatch_finops_reports(db)
                await batch_runner.resume_paused_peak_jobs()
                await batch_runner.reap_stale_leased_jobs()
        except Exception as exc:
            logger.warning("[OmniGate SunsetScheduler] poll error: %s", exc)
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=interval)
        except asyncio.TimeoutError:
            continue
