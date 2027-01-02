from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import time
from typing import Any

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import delete

from app.config import settings
from app.db.database import AsyncSessionLocal
from app.db.models import AuditLog
from app.main import app


@pytest.fixture()
def client():
    orig_auth = settings.omnigate_admin_auth_enabled
    settings.omnigate_admin_auth_enabled = False
    try:
        with TestClient(app) as tc:
            yield tc
    finally:
        settings.omnigate_admin_auth_enabled = orig_auth


def _run_async(coro: Any) -> Any:
    return asyncio.run(coro)


# ==================== R7-UE-01: EXACT STATS TIMESERIES UTC BUCKET BOUNDS ====================


def test_stats_timeseries_exact_utc_bucket_bounds_hourly_and_daily(client: TestClient):
    orig_tz = settings.omnigate_timezone_offset_hours
    settings.omnigate_timezone_offset_hours = 8
    ts = int(time.time() * 1000)
    marker = f"r7_ue01_stats_{ts}"

    # Anchor to a clean whole-hour UTC timestamp 3 hours ago (always inside 24h & 7d)
    now_utc = datetime.now(timezone.utc)
    anchor_hour_utc = now_utc.replace(minute=0, second=0, microsecond=0) - timedelta(hours=3)
    prev_hour_utc = anchor_hour_utc - timedelta(seconds=1)
    mid_hour_utc = anchor_hour_utc + timedelta(minutes=25)
    next_hour_utc = anchor_hour_utc + timedelta(hours=1)

    # Also place a row right at business-day midnight (UTC+8 00:00:00 == UTC 16:00:00) 2 days ago
    two_days_ago = (now_utc - timedelta(days=2)).replace(hour=16, minute=0, second=0, microsecond=0)

    rid_prev = f"{marker}_prev"
    rid_start = f"{marker}_start"
    rid_mid = f"{marker}_mid"
    rid_next = f"{marker}_next"
    rid_midnight = f"{marker}_midnight"
    all_rids = [rid_prev, rid_start, rid_mid, rid_next, rid_midnight]

    async def _seed() -> None:
        async with AsyncSessionLocal() as db:
            db.add_all(
                [
                    AuditLog(
                        request_id=rid_prev,
                        key_value="og-key-r7-stats",
                        logical_model="mock-gpt-4o",
                        provider_name="mock-provider",
                        status_code=200,
                        ttft_ms=100,
                        prompt_tokens=10,
                        completion_tokens=20,
                        cost_cny=0.001,
                        prompt_preview=marker,
                        created_at=prev_hour_utc,
                    ),
                    AuditLog(
                        request_id=rid_start,
                        key_value="og-key-r7-stats",
                        logical_model="mock-gpt-4o",
                        provider_name="mock-provider",
                        status_code=200,
                        ttft_ms=120,
                        prompt_tokens=15,
                        completion_tokens=25,
                        cost_cny=0.002,
                        prompt_preview=marker,
                        created_at=anchor_hour_utc,
                    ),
                    AuditLog(
                        request_id=rid_mid,
                        key_value="og-key-r7-stats",
                        logical_model="mock-gpt-4o",
                        provider_name="mock-provider",
                        status_code=500,
                        ttft_ms=0,
                        prompt_tokens=5,
                        completion_tokens=0,
                        cost_cny=0.0,
                        prompt_preview=marker,
                        created_at=mid_hour_utc,
                    ),
                    AuditLog(
                        request_id=rid_next,
                        key_value="og-key-r7-stats",
                        logical_model="mock-gpt-4o",
                        provider_name="mock-provider",
                        status_code=200,
                        ttft_ms=110,
                        prompt_tokens=10,
                        completion_tokens=10,
                        cost_cny=0.001,
                        prompt_preview=marker,
                        created_at=next_hour_utc,
                    ),
                    AuditLog(
                        request_id=rid_midnight,
                        key_value="og-key-r7-stats",
                        logical_model="mock-gpt-4o",
                        provider_name="mock-provider",
                        status_code=200,
                        ttft_ms=90,
                        prompt_tokens=12,
                        completion_tokens=18,
                        cost_cny=0.001,
                        prompt_preview=marker,
                        created_at=two_days_ago,
                    ),
                ]
            )
            await db.commit()

    async def _cleanup() -> None:
        async with AsyncSessionLocal() as db:
            await db.execute(delete(AuditLog).where(AuditLog.request_id.in_(all_rids)))
            await db.commit()

    _run_async(_seed())
    try:
        tz_bj = timezone(timedelta(hours=8))

        # 1. Hourly granularity via both range=24h and hours=24
        for query_params in ({"range": "24h"}, {"hours": 24}):
            res_24h = client.get("/api/stats", params=query_params)
            assert res_24h.status_code == 200, res_24h.text
            body_24h = res_24h.json()
            assert body_24h["timeseries_granularity"] == "hour"
            assert body_24h["timezone_offset_hours"] == 8
            ts_list = body_24h["timeseries"]
            assert len(ts_list) > 0

            for bucket in ts_list:
                for key in ("label", "bucket_start", "bucket_end", "requests", "tokens", "errors", "avg_ttft_ms", "cost_cny"):
                    assert key in bucket
                b_start = datetime.fromisoformat(bucket["bucket_start"])
                b_end = datetime.fromisoformat(bucket["bucket_end"])
                assert b_start.utcoffset() == timedelta(0)
                assert b_end.utcoffset() == timedelta(0)
                assert b_end - b_start == timedelta(hours=1)
                expected_label = b_start.astimezone(tz_bj).strftime("%m-%d %H:00")
                assert bucket["label"] == expected_label

            # Find our anchor hour bucket and drill down via /api/logs
            anchor_bucket = next(
                (b for b in ts_list if datetime.fromisoformat(b["bucket_start"]) == anchor_hour_utc),
                None,
            )
            assert anchor_bucket is not None, f"Anchor bucket {anchor_hour_utc.isoformat()} not found in {ts_list}"
            assert datetime.fromisoformat(anchor_bucket["bucket_end"]) == next_hour_utc

            drill = client.get(
                "/api/logs",
                params={
                    "q": marker,
                    "start_time": anchor_bucket["bucket_start"],
                    "end_time": anchor_bucket["bucket_end"],
                },
            )
            assert drill.status_code == 200, drill.text
            assert {r["request_id"] for r in drill.json()} == {rid_start, rid_mid}

        # 2. Daily granularity via both range=7d and days=7
        for query_params in ({"range": "7d"}, {"days": 7}):
            res_7d = client.get("/api/stats", params=query_params)
            assert res_7d.status_code == 200, res_7d.text
            body_7d = res_7d.json()
            assert body_7d["timeseries_granularity"] == "day"
            ts_days = body_7d["timeseries"]
            assert len(ts_days) > 0

            for bucket in ts_days:
                b_start = datetime.fromisoformat(bucket["bucket_start"])
                b_end = datetime.fromisoformat(bucket["bucket_end"])
                assert b_start.utcoffset() == timedelta(0)
                assert b_end.utcoffset() == timedelta(0)
                assert b_end - b_start == timedelta(days=1)
                # In UTC+8, daily midnight is 16:00:00+00:00
                assert b_start.hour == 16 and b_start.minute == 0 and b_start.second == 0
                expected_label = b_start.astimezone(tz_bj).strftime("%m-%d")
                assert bucket["label"] == expected_label

            midnight_bucket = next(
                (b for b in ts_days if datetime.fromisoformat(b["bucket_start"]) == two_days_ago),
                None,
            )
            assert midnight_bucket is not None
            drill_day = client.get(
                "/api/logs",
                params={
                    "q": marker,
                    "start_time": midnight_bucket["bucket_start"],
                    "end_time": midnight_bucket["bucket_end"],
                },
            )
            assert drill_day.status_code == 200, drill_day.text
            assert rid_midnight in {r["request_id"] for r in drill_day.json()}
    finally:
        settings.omnigate_timezone_offset_hours = orig_tz
        _run_async(_cleanup())


# ==================== R7-UE-01: EXACT START_TIME / END_TIME LOG FILTERING ====================


def test_logs_and_export_exact_start_end_time_filtering_and_validation(client: TestClient):
    ts = int(time.time() * 1000)
    marker = f"r7_ue01_logs_{ts}"

    # Place timestamps 72 hours in the past so hours=1 would exclude them all
    window_start = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0) - timedelta(hours=72)
    window_end = window_start + timedelta(hours=1)

    rid_before = f"{marker}_before"
    rid_at_start = f"{marker}_at_start"
    rid_inside = f"{marker}_inside"
    rid_at_end = f"{marker}_at_end"
    all_rids = [rid_before, rid_at_start, rid_inside, rid_at_end]

    async def _seed() -> None:
        async with AsyncSessionLocal() as db:
            db.add_all(
                [
                    AuditLog(
                        request_id=rid_before,
                        key_value="og-key-r7-logs",
                        logical_model="mock-gpt-4o",
                        provider_name="mock-provider",
                        status_code=200,
                        prompt_preview=f"{marker} before window",
                        created_at=window_start - timedelta(seconds=1),
                    ),
                    AuditLog(
                        request_id=rid_at_start,
                        key_value="og-key-r7-logs",
                        logical_model="mock-gpt-4o",
                        provider_name="mock-provider",
                        status_code=200,
                        prompt_preview=f"{marker} exact start boundary",
                        created_at=window_start,
                    ),
                    AuditLog(
                        request_id=rid_inside,
                        key_value="og-key-r7-logs",
                        logical_model="mock-gpt-4o",
                        provider_name="mock-provider",
                        status_code=200,
                        prompt_preview=f"{marker} inside window",
                        created_at=window_start + timedelta(minutes=30),
                    ),
                    AuditLog(
                        request_id=rid_at_end,
                        key_value="og-key-r7-logs",
                        logical_model="mock-gpt-4o",
                        provider_name="mock-provider",
                        status_code=200,
                        prompt_preview=f"{marker} exact end boundary excluded",
                        created_at=window_end,
                    ),
                ]
            )
            await db.commit()

    async def _cleanup() -> None:
        async with AsyncSessionLocal() as db:
            await db.execute(delete(AuditLog).where(AuditLog.request_id.in_(all_rids)))
            await db.commit()

    _run_async(_seed())
    try:
        start_z = window_start.strftime("%Y-%m-%dT%H:%M:%SZ")
        end_z = window_end.strftime("%Y-%m-%dT%H:%M:%SZ")
        start_bj = window_start.astimezone(timezone(timedelta(hours=8))).isoformat()
        end_utc_offset = window_end.isoformat()

        # Sanity: hours=1 alone excludes all 72h-old rows
        res_hours_only = client.get("/api/logs", params={"q": marker, "hours": 1})
        assert res_hours_only.status_code == 200
        assert res_hours_only.json() == []

        # 1. Half-open [start_time, end_time) with trailing Z on /api/logs (and overrides hours=1)
        res_z = client.get(
            "/api/logs",
            params={"q": marker, "hours": 1, "start_time": start_z, "end_time": end_z},
        )
        assert res_z.status_code == 200, res_z.text
        assert {r["request_id"] for r in res_z.json()} == {rid_at_start, rid_inside}

        # 2. Paginated /api/logs with explicit +08:00 / +00:00 offsets
        res_offset = client.get(
            "/api/logs",
            params={
                "q": marker,
                "hours": 1,
                "start_time": start_bj,
                "end_time": end_utc_offset,
                "paginated": "true",
            },
        )
        assert res_offset.status_code == 200, res_offset.text
        offset_body = res_offset.json()
        assert offset_body["total"] == 2
        assert {r["request_id"] for r in offset_body["items"]} == {rid_at_start, rid_inside}

        # 3. Single-sided bounds also take precedence over hours
        res_start_only = client.get(
            "/api/logs",
            params={"q": marker, "hours": 1, "start_time": start_z},
        )
        assert res_start_only.status_code == 200, res_start_only.text
        assert {r["request_id"] for r in res_start_only.json()} == {rid_at_start, rid_inside, rid_at_end}

        res_end_only = client.get(
            "/api/logs",
            params={"q": marker, "hours": 1, "end_time": end_z},
        )
        assert res_end_only.status_code == 200, res_end_only.text
        assert {r["request_id"] for r in res_end_only.json()} == {rid_before, rid_at_start, rid_inside}

        # 4. /api/logs/export (JSON & CSV) with exact start_time / end_time overriding hours=1
        res_exp_json = client.get(
            "/api/logs/export",
            params={"format": "json", "q": marker, "hours": 1, "start_time": start_z, "end_time": end_z},
        )
        assert res_exp_json.status_code == 200, res_exp_json.text
        assert {r["request_id"] for r in res_exp_json.json()} == {rid_at_start, rid_inside}

        res_exp_csv = client.get(
            "/api/logs/export",
            params={"format": "csv", "q": marker, "hours": 1, "start_time": start_bj, "end_time": end_utc_offset},
        )
        assert res_exp_csv.status_code == 200, res_exp_csv.text
        csv_text = res_exp_csv.content.decode("utf-8-sig")
        assert rid_at_start in csv_text
        assert rid_inside in csv_text
        assert rid_before not in csv_text
        assert rid_at_end not in csv_text

        # 5. Malformed timestamps return HTTP 400 on both /api/logs and /api/logs/export
        for bad_params in (
            {"start_time": "not-a-timestamp"},
            {"end_time": "2026-99-99T00:00:00Z"},
            {"start_time": start_z, "end_time": "bad-end"},
        ):
            r_logs_bad = client.get("/api/logs", params=bad_params)
            assert r_logs_bad.status_code == 400, f"Expected 400 for /api/logs {bad_params}, got {r_logs_bad.status_code}"

            r_exp_bad = client.get("/api/logs/export", params={"format": "json", **bad_params})
            assert r_exp_bad.status_code == 400, f"Expected 400 for /api/logs/export {bad_params}, got {r_exp_bad.status_code}"
    finally:
        _run_async(_cleanup())
