from __future__ import annotations

from datetime import datetime, timezone
import gzip
import json
import logging
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.log_storage.base import ObjectBlobStore
from app.db.models import AdminAuditLog, AuditLog, QualityEvalRecord, ShadowCompareRecord

logger = logging.getLogger("omnigate.log_storage.archiver")


def _encode_jsonl_gz(records: list[dict[str, Any]]) -> bytes:
    body = "\n".join(json.dumps(r, ensure_ascii=False, separators=(",", ":")) for r in records) + "\n"
    return gzip.compress(body.encode("utf-8"), compresslevel=6)


async def archive_expired_records(
    db: AsyncSession,
    blob_store: ObjectBlobStore,
    *,
    cutoff: datetime | None,
    include_admin_audit: bool = False,
) -> dict[str, Any]:
    """Export soon-to-be-deleted records into gzip-compressed JSONL archives on ObjectBlobStore."""
    if not blob_store.is_external:
        return {
            "archived": False,
            "reason": "object_store_inline",
            "archive_uris": [],
            "counts": {},
        }

    stamp = datetime.now(timezone.utc)
    day_prefix = stamp.strftime("%Y/%m/%d")
    ts_suffix = stamp.strftime("%Y%m%dT%H%M%SZ")

    uris: list[str] = []
    counts: dict[str, int] = {}

    async def _export_table(
        category: str,
        model_cls: Any,
        serializer: Any,
    ) -> None:
        stmt = select(model_cls)
        if cutoff is not None:
            stmt = stmt.where(model_cls.created_at < cutoff)
        stmt = stmt.order_by(model_cls.id)
        rows = (await db.execute(stmt)).scalars().all()
        if not rows:
            counts[category] = 0
            return
        records = [serializer(r) for r in rows]
        key = f"archive/{category}/{day_prefix}/{category}_{ts_suffix}.jsonl.gz"
        uri = await blob_store.put_bytes(key, _encode_jsonl_gz(records), content_type="application/gzip")
        uris.append(uri)
        counts[category] = len(records)

    await _export_table(
        "audit_logs",
        AuditLog,
        lambda r: {
            "id": r.id,
            "request_id": r.request_id,
            "key_value": r.key_value,
            "logical_model": r.logical_model,
            "provider_name": r.provider_name,
            "provider_key_label": r.provider_key_label,
            "status_code": r.status_code,
            "tags": r.tags,
            "ttft_ms": r.ttft_ms,
            "total_ms": r.total_ms,
            "prompt_tokens": r.prompt_tokens,
            "completion_tokens": r.completion_tokens,
            "cached_tokens": r.cached_tokens,
            "cache_write_tokens": r.cache_write_tokens,
            "free_tokens_consumed": r.free_tokens_consumed,
            "cost_cny": r.cost_cny,
            "department": r.department,
            "caller_user": r.caller_user,
            "caller_trace_id": r.caller_trace_id,
            "cost_tags": r.cost_tags,
            "prompt_preview": r.prompt_preview,
            "request_payload_json": getattr(r, "request_payload_json", "") or "",
            "plugin_trace_json": getattr(r, "plugin_trace_json", "") or "",
            "payload_uri": getattr(r, "payload_uri", "") or "",
            "trace_ref": getattr(r, "trace_ref", "") or "",
            "created_at": r.created_at.isoformat() if r.created_at else None,
        },
    )

    await _export_table(
        "quality_eval_records",
        QualityEvalRecord,
        lambda r: {
            "id": r.id,
            "request_id": r.request_id,
            "logical_model": r.logical_model,
            "provider_name": r.provider_name,
            "judge_model": r.judge_model,
            "score": r.score,
            "dimensions_json": r.dimensions_json,
            "reason": r.reason,
            "detail_ref": getattr(r, "detail_ref", "") or "",
            "created_at": r.created_at.isoformat() if r.created_at else None,
        },
    )

    await _export_table(
        "shadow_compare_records",
        ShadowCompareRecord,
        lambda r: {
            "id": r.id,
            "primary_request_id": r.primary_request_id,
            "primary_model": r.primary_model,
            "shadow_model": r.shadow_model,
            "primary_ms": r.primary_ms,
            "shadow_ms": r.shadow_ms,
            "primary_cost_cny": r.primary_cost_cny,
            "shadow_cost_cny": r.shadow_cost_cny,
            "primary_tokens": r.primary_tokens,
            "shadow_tokens": r.shadow_tokens,
            "primary_score": r.primary_score,
            "shadow_score": r.shadow_score,
            "shadow_status": r.shadow_status,
            "detail_ref": getattr(r, "detail_ref", "") or "",
            "created_at": r.created_at.isoformat() if r.created_at else None,
        },
    )

    if include_admin_audit:
        await _export_table(
            "admin_audit_logs",
            AdminAuditLog,
            lambda r: {
                "id": r.id,
                "actor_username": r.actor_username,
                "actor_role": r.actor_role,
                "action": r.action,
                "resource_type": r.resource_type,
                "resource_name": r.resource_name,
                "detail": r.detail,
                "client_ip": r.client_ip,
                "created_at": r.created_at.isoformat() if r.created_at else None,
            },
        )

    return {
        "archived": bool(uris),
        "reason": "ok" if uris else "no_expired_records",
        "archive_uris": uris,
        "counts": counts,
    }
