from __future__ import annotations

import asyncio
import json
import logging
import re
import secrets
import time
from typing import Any

import httpx
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.core.http_client import get_http_client
from app.core.security import decrypt_secret, encrypt_secret, validate_upstream_base_url_async
from app.db.models import SystemSetting

logger = logging.getLogger("omnigate.otel")

OTEL_SETTING_KEY = "otel_config"
_TRACEPARENT_RE = re.compile(r"^([0-9a-f]{2})-([0-9a-f]{32})-([0-9a-f]{16})-[0-9a-f]{2}$")
_ZERO_TRACE_ID = "0" * 32
_ZERO_SPAN_ID = "0" * 16


def parse_traceparent(header_val: str | None) -> tuple[str, str]:
    """Parse W3C traceparent header -> (trace_id_hex32, parent_span_id_hex16)."""
    if header_val:
        m = _TRACEPARENT_RE.match(header_val.strip().lower())
        if m:
            version, trace_id, span_id = m.group(1), m.group(2), m.group(3)
            if version != "ff" and trace_id != _ZERO_TRACE_ID and span_id != _ZERO_SPAN_ID:
                return trace_id, span_id
    return secrets.token_hex(16), ""


class OTelExporter:
    """Zero-dependency OpenTelemetry OTLP/HTTP JSON span exporter (Jaeger / Tempo / Langfuse / Collector)."""

    _MAX_IN_FLIGHT = 16

    def __init__(self) -> None:
        self._enabled: bool = bool(settings.omnigate_otlp_endpoint.strip())
        self._endpoint: str = settings.omnigate_otlp_endpoint.strip()
        self._service_name: str = settings.omnigate_otlp_service_name or "omnigate-gateway"
        self._headers_raw: str = settings.omnigate_otlp_headers.strip()
        self._exported_count: int = 0
        self._error_count: int = 0
        self._last_error: str = ""
        self._bg_tasks: set[asyncio.Task[Any]] = set()

    @staticmethod
    def _mask_headers(raw: str) -> str:
        if not raw:
            return ""
        masked_parts: list[str] = []
        for part in raw.split(","):
            if "=" in part:
                k, v = part.split("=", 1)
                clean_k = k.strip()
                clean_v = v.strip()
                if clean_k:
                    masked_parts.append(f"{clean_k}=***" if clean_v else f"{clean_k}=")
        return ", ".join(masked_parts)

    def get_config(self) -> dict[str, Any]:
        return {
            "enabled": self._enabled,
            "endpoint": self._endpoint,
            "service_name": self._service_name,
            "headers": self._mask_headers(self._headers_raw),
            "has_headers": bool(self._headers_raw),
            "exported_spans": self._exported_count,
            "export_errors": self._error_count,
            "last_error": self._last_error,
        }

    async def sync_from_db(self, db: AsyncSession) -> dict[str, Any]:
        row = await db.get(SystemSetting, OTEL_SETTING_KEY)
        if row and row.value_json:
            try:
                data = json.loads(row.value_json)
                if isinstance(data, dict):
                    self._enabled = bool(data.get("enabled", self._enabled))
                    self._endpoint = str(data.get("endpoint", self._endpoint) or "").strip()
                    self._service_name = str(data.get("service_name", self._service_name) or "omnigate-gateway").strip()
                    raw_hdr = str(data.get("headers", self._headers_raw) or "").strip()
                    self._headers_raw = decrypt_secret(raw_hdr) if raw_hdr else ""
            except json.JSONDecodeError:
                pass
        return self.get_config()

    async def save_config(self, db: AsyncSession, payload: dict[str, Any]) -> dict[str, Any]:
        from urllib.parse import urlsplit

        next_enabled = bool(payload.get("enabled", False))
        next_endpoint = str(payload.get("endpoint") or "").strip()
        next_service_name = str(payload.get("service_name") or "omnigate-gateway").strip()
        if next_endpoint:
            await validate_upstream_base_url_async(next_endpoint, "custom_openai")
        old_p = urlsplit(self._endpoint or "")
        new_p = urlsplit(next_endpoint)
        origin_changed = bool(self._endpoint) and (
            (old_p.scheme.lower(), old_p.netloc.lower()) != (new_p.scheme.lower(), new_p.netloc.lower())
        )

        # Parse existing headers for per-key merge so editing one header preserves other masked ("***") secrets,
        # while NEVER carrying old secret headers over to a different endpoint host.
        existing_map: dict[str, str] = {}
        if not origin_changed:
            for part in (self._headers_raw or "").split(","):
                if "=" in part:
                    ek, ev = part.split("=", 1)
                    ek_c = ek.strip()
                    if ek_c:
                        existing_map[ek_c] = ev.strip()

        incoming_headers = str(payload.get("headers") or "").strip()
        if not incoming_headers:
            next_headers = "" if (origin_changed or not payload.get("keep_existing_headers")) else self._headers_raw
        else:
            merged_parts: list[str] = []
            for part in incoming_headers.split(","):
                if "=" not in part:
                    continue
                k, v = part.split("=", 1)
                clean_k = k.replace("\r", "").replace("\n", "").strip()
                clean_v = v.replace("\r", "").replace("\n", "").strip()
                if not clean_k:
                    continue
                if clean_v == "***":
                    if clean_k in existing_map and not origin_changed:
                        merged_parts.append(f"{clean_k}={existing_map[clean_k]}")
                    # Never persist literal "***" or carry secrets across origin changes
                    continue
                merged_parts.append(f"{clean_k}={clean_v}")
            next_headers = ", ".join(merged_parts)
        stored = {
            "enabled": next_enabled,
            "endpoint": next_endpoint,
            "service_name": next_service_name,
            "headers": encrypt_secret(next_headers) if next_headers else "",
        }
        row = await db.get(SystemSetting, OTEL_SETTING_KEY)
        if row is None:
            db.add(SystemSetting(key=OTEL_SETTING_KEY, value_json=json.dumps(stored, ensure_ascii=False)))
        else:
            row.value_json = json.dumps(stored, ensure_ascii=False)
        await db.commit()
        self._enabled = next_enabled
        self._endpoint = next_endpoint
        self._service_name = next_service_name
        self._headers_raw = next_headers
        return self.get_config()

    def _build_headers(self) -> dict[str, str]:
        hdrs = {"Content-Type": "application/json"}
        for part in self._headers_raw.split(","):
            if "=" in part:
                k, v = part.split("=", 1)
                clean_k = k.replace("\r", "").replace("\n", "").strip()
                clean_v = v.replace("\r", "").replace("\n", "").strip()
                if clean_k:
                    hdrs[clean_k] = clean_v
        return hdrs

    @staticmethod
    def _attr(key: str, val: Any) -> dict[str, Any]:
        if isinstance(val, bool):
            return {"key": key, "value": {"boolValue": val}}
        if isinstance(val, int):
            return {"key": key, "value": {"intValue": str(val)}}
        if isinstance(val, float):
            return {"key": key, "value": {"doubleValue": val}}
        return {"key": key, "value": {"stringValue": str(val)}}

    def build_otlp_payload(self, ctx: Any, provider_label: str) -> dict[str, Any]:
        end_ns = time.time_ns()
        dur_ns = max(1, int(getattr(ctx, "total_ms", 1) or 1)) * 1_000_000
        start_ns = end_ns - dur_ns
        trace_id, parent_span_id = parse_traceparent(getattr(ctx, "caller_trace_id", ""))
        root_span_id = secrets.token_hex(8)

        root_attrs = [
            self._attr("gen_ai.system", provider_label),
            self._attr("gen_ai.request.model", getattr(ctx, "logical_model", "")),
            self._attr("gen_ai.usage.input_tokens", int(getattr(ctx, "prompt_tokens", 0) or 0)),
            self._attr("gen_ai.usage.output_tokens", int(getattr(ctx, "completion_tokens", 0) or 0)),
            self._attr("omnigate.request_id", getattr(ctx, "request_id", "")),
            self._attr("omnigate.cost_cny", float(getattr(ctx, "cost_cny", 0.0) or 0.0)),
            self._attr("omnigate.ttft_ms", int(getattr(ctx, "ttft_ms", 0) or 0)),
            self._attr("omnigate.cache_hit", bool(getattr(ctx, "cache_hit", False))),
            self._attr("http.status_code", int(getattr(ctx, "status_code", 200) or 200)),
        ]
        root_span: dict[str, Any] = {
            "traceId": trace_id,
            "spanId": root_span_id,
            "name": f"chat {getattr(ctx, 'logical_model', 'unknown')}",
            "kind": 2,  # SERVER
            "startTimeUnixNano": str(start_ns),
            "endTimeUnixNano": str(end_ns),
            "attributes": root_attrs,
            "status": {"code": 1 if getattr(ctx, "status_code", 200) == 200 else 2},
        }
        if parent_span_id:
            root_span["parentSpanId"] = parent_span_id

        spans = [root_span]
        cursor_ns = start_ns
        for tr in getattr(ctx, "plugin_trace", []) or []:
            p_dur = max(100_000, int(float(getattr(tr, "duration_ms", 0.5) or 0.5) * 1_000_000))
            spans.append(
                {
                    "traceId": trace_id,
                    "spanId": secrets.token_hex(8),
                    "parentSpanId": root_span_id,
                    "name": f"plugin.{tr.plugin}",
                    "kind": 1,  # INTERNAL
                    "startTimeUnixNano": str(cursor_ns),
                    "endTimeUnixNano": str(min(end_ns, cursor_ns + p_dur)),
                    "attributes": [
                        self._attr("omnigate.plugin.phase", tr.phase),
                        self._attr("omnigate.plugin.priority", int(tr.priority)),
                        self._attr("omnigate.plugin.status", tr.status),
                    ],
                    "status": {"code": 1 if tr.status == "ok" else 2},
                }
            )
            cursor_ns = min(end_ns, cursor_ns + p_dur)

        return {
            "resourceSpans": [
                {
                    "resource": {
                        "attributes": [
                            self._attr("service.name", self._service_name),
                            self._attr("service.version", "3.1.0"),
                        ]
                    },
                    "scopeSpans": [{"scope": {"name": "omnigate.proxy"}, "spans": spans}],
                }
            ]
        }

    async def _send_payload(self, payload: dict[str, Any]) -> None:
        if not self._endpoint:
            return
        try:
            await validate_upstream_base_url_async(self._endpoint, "custom_openai")
            client = get_http_client()
            resp = await client.post(
                self._endpoint,
                headers=self._build_headers(),
                json=payload,
                timeout=httpx.Timeout(5.0),
            )
            if resp.status_code < 300:
                span_cnt = len(payload["resourceSpans"][0]["scopeSpans"][0]["spans"])
                self._exported_count += span_cnt
                self._last_error = ""
            else:
                self._error_count += 1
                self._last_error = f"HTTP {resp.status_code}: {resp.text[:160]}"
        except Exception as exc:
            self._error_count += 1
            self._last_error = str(exc)[:180]
            logger.debug("[OmniGate OTel] export failed: %s", exc)

    def export_async(self, ctx: Any, provider_label: str) -> None:
        if not self._enabled or not self._endpoint:
            return
        if len(self._bg_tasks) >= self._MAX_IN_FLIGHT:
            self._error_count += 1
            self._last_error = "OTel export queue saturated (dropped span batch)"
            return
        payload = self.build_otlp_payload(ctx, provider_label)
        try:
            task = asyncio.get_running_loop().create_task(self._send_payload(payload))
            self._bg_tasks.add(task)
            task.add_done_callback(self._bg_tasks.discard)
        except RuntimeError:
            pass


otel_exporter = OTelExporter()
