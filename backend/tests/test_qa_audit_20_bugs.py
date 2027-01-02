from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.api.admin import _validate_external_plugin_ast
from app.api.protocols_ext import OpenAIResponsesRequest, _translate_responses_input
from app.api.realtime_ws import _RealtimeSessionMeter, _settle_incremental_cost
from app.config import settings
from app.core.billing_rules import RealtimeWebSocketBillingPlugin
from app.core.cluster.redis_backend import RedisClusterBackend
from app.core.dataplane_contract import REDIS_COORDINATION_CONTRACT
from app.core.plugin_engine import BasePlugin, PluginContext, plugin_manager
from app.core.plugin_loader import load_external_plugins, validate_external_plugin_ast
from app.core.protocol_plugins import BaseInboundProtocolPlugin, inbound_protocol_registry
from app.core.task_service import (
    _atomic_reserve_app_budget,
    cancel_gateway_task,
    poll_gateway_task,
    submit_async_video_task,
)
from app.db.database import AsyncSessionLocal
from app.db.models import (
    DepartmentBudget,
    EndUserQuota,
    GatewayTask,
    Provider,
    ProviderModel,
    VirtualKey,
)
from app.main import app
from app.plugins.semantic_cache import SemanticCachePlugin


# ---------------------------------------------------------------------------
# B-01: External plugin AST allowlist & loader-side enforcement
# ---------------------------------------------------------------------------
def test_b01_external_plugin_ast_blocks_unlisted_modules_aliases_and_loader(tmp_path: Path) -> None:
    # 1. Previously unblocked modules (asyncio / linecache / platform / _io / nt) must be rejected
    for bad_code in [
        "import asyncio\n",
        "from linecache import getline\n",
        "import platform\n",
        "import _io\n",
        "f = open\n",
        "fns = [eval]\n",
        "x = ().__class__.__bases__\n",
        "from app.core.plugin_engine import *\n",
    ]:
        with pytest.raises(ValueError):
            validate_external_plugin_ast(bad_code, "evil.py")
        with pytest.raises(HTTPException) as exc_info:
            _validate_external_plugin_ast(bad_code, "evil.py")
        assert exc_info.value.status_code == 400

    # 2. Direct disk drop into plugins_ext/ is ALSO blocked by load_external_plugins() before exec_module
    evil_file = tmp_path / "bypass_drop.py"
    marker_file = tmp_path / "pwned.txt"
    evil_file.write_text(
        f"fn = open\nfn({str(marker_file)!r}, 'w').write('pwned')\n",
        encoding="utf-8",
    )
    res = load_external_plugins(tmp_path)
    try:
        assert not marker_file.exists(), "Evil plugin executed despite AST guard!"
        assert any(e["file"] == "bypass_drop.py" for e in res["errors"])
    finally:
        load_external_plugins()


# ---------------------------------------------------------------------------
# B-02: DELETE /api/providers refunds unsettled GatewayTask reserved_cny
# ---------------------------------------------------------------------------
def test_b02_delete_provider_refunds_unsettled_async_task_reserved_cny() -> None:
    prev_auth = settings.omnigate_admin_auth_enabled
    settings.omnigate_admin_auth_enabled = False
    try:
        with TestClient(app) as client:
            # Create dedicated provider + model + app key
            p_res = client.post(
                "/api/providers",
                json={
                    "name": "b02_tmp_provider",
                    "adapter_type": "custom_openai",
                    "base_url": "https://api.openai.com/v1",
                    "enabled": True,
                },
            )
            assert p_res.status_code in (200, 201), p_res.text
            prov_id = p_res.json()["id"]

            k_res = client.post(
                "/api/keys",
                json={
                    "name": "b02_tmp_app",
                    "budget_cny": 20.0,
                    "model_access_mode": "all",
                },
            )
            assert k_res.status_code in (200, 201), k_res.text
            app_key_id = k_res.json()["id"]

            async def _seed_task() -> str:
                async with AsyncSessionLocal() as db:
                    ok = await _atomic_reserve_app_budget(db, app_key_id, 6.5)
                    assert ok
                    now = datetime.now(timezone.utc)
                    tid = "og_task_b02_refund_test"
                    db.add(
                        GatewayTask(
                            task_id=tid,
                            request_id="req_b02_test",
                            capability="videos",
                            app_key_id=app_key_id,
                            logical_model="b02-video-model",
                            provider_id=prov_id,
                            provider_name="b02_tmp_provider",
                            upstream_task_id="up_b02",
                            status="running",
                            billing_status="reserved",
                            reserved_cny=6.5,
                            expires_at=now + timedelta(hours=1),
                        )
                    )
                    await db.commit()
                    return tid

            tid = asyncio.run(_seed_task())

            # Delete provider -> must settle & refund reserved_cny back to 0.0
            del_res = client.delete(f"/api/providers/{prov_id}")
            assert del_res.status_code == 200, del_res.text

            async def _verify_and_cleanup() -> None:
                async with AsyncSessionLocal() as db:
                    vk = await db.get(VirtualKey, app_key_id)
                    assert vk is not None
                    assert abs(float(vk.reserved_cny or 0.0)) < 1e-6, f"Leaked reserved_cny={vk.reserved_cny}"
                    t_row = (await db.execute(select(GatewayTask).where(GatewayTask.task_id == tid))).scalar_one_or_none()
                    if t_row is not None:
                        assert t_row.status == "failed"
                        assert t_row.billing_status == "refunded"
                        assert t_row.provider_id is None
                        await db.delete(t_row)
                    await db.delete(vk)
                    await db.commit()

            asyncio.run(_verify_and_cleanup())
    finally:
        settings.omnigate_admin_auth_enabled = prev_auth


# ---------------------------------------------------------------------------
# B-03: submit_async_video_task refunds reserved_cny on post-reserve crash/cancel
# ---------------------------------------------------------------------------
def test_b03_submit_async_video_task_refunds_reserved_cny_on_log_storage_failure() -> None:
    prev_auth = settings.omnigate_admin_auth_enabled
    settings.omnigate_admin_auth_enabled = False
    try:
        with TestClient(app):
            async def _run() -> None:
                async with AsyncSessionLocal() as db:
                    prov = Provider(
                        name="b03_mock_prov",
                        adapter_type="mock",
                        base_url="mock://b03-video",
                        enabled=True,
                    )
                    db.add(prov)
                    await db.flush()
                    pm = ProviderModel(
                        provider_id=prov.id,
                        model_name="b03-video-async",
                        upstream_model="b03-video-async",
                        execution_config_json='{"execution_mode":"async","min_async_reserve_cny":4.25}',
                        enabled=True,
                    )
                    db.add(pm)
                    vk = VirtualKey(
                        name="b03_app",
                        key_value="sk-b03-test-key",
                        key_masked="sk-b03****",
                        budget_cny=50.0,
                        used_cny=0.0,
                        reserved_cny=0.0,
                        active=True,
                    )
                    db.add(vk)
                    await db.commit()
                    await db.refresh(prov)
                    await db.refresh(pm)
                    await db.refresh(vk)
                    prov_id = int(prov.id)
                    vk_id = int(vk.id)

                    class _Cand:
                        provider = prov
                        provider_model = pm
                        api_key_record = None
                        key_label = "mock"
                        api_key_secret = ""
                        display_target = "b03_mock_prov/b03-video-async"

                    ctx = PluginContext(
                        api_key="sk-b03-test-key",
                        logical_model="b03-video-async",
                        messages=[],
                        db=db,
                    )
                    ctx.key_record = vk
                    ctx.route_candidates = [_Cand()]  # type: ignore[list-item]

                    try:
                        with patch(
                            "app.core.task_service.log_storage.write_audit_artifacts",
                            new=AsyncMock(side_effect=RuntimeError("simulated object store failure")),
                        ):
                            with pytest.raises(RuntimeError, match="simulated object store failure"):
                                await submit_async_video_task(
                                    ctx,
                                    {"model": "b03-video-async", "prompt": "a cat running"},
                                )
                        # Verify reserved_cny was atomically refunded!
                        async with AsyncSessionLocal() as check_db:
                            vk_fresh = await check_db.get(VirtualKey, vk_id)
                            assert vk_fresh is not None
                            assert abs(float(vk_fresh.reserved_cny or 0.0)) < 1e-6, (
                                f"reserved_cny leaked: {vk_fresh.reserved_cny}"
                            )
                    finally:
                        async with AsyncSessionLocal() as clean_db:
                            p_del = await clean_db.get(Provider, prov_id)
                            if p_del is not None:
                                await clean_db.delete(p_del)
                            k_del = await clean_db.get(VirtualKey, vk_id)
                            if k_del is not None:
                                await clean_db.delete(k_del)
                            await clean_db.commit()

            asyncio.run(_run())
    finally:
        settings.omnigate_admin_auth_enabled = prev_auth


# ---------------------------------------------------------------------------
# B-04: poll_gateway_task guarded SQL UPDATE never resurrects canceled task
# ---------------------------------------------------------------------------
def test_b04_poll_gateway_task_cannot_resurrect_concurrently_canceled_task() -> None:
    prev_auth = settings.omnigate_admin_auth_enabled
    settings.omnigate_admin_auth_enabled = False
    try:
        with TestClient(app):
            async def _run() -> None:
                async with AsyncSessionLocal() as db:
                    prov = Provider(
                        name="b04_http_prov",
                        adapter_type="custom_openai",
                        base_url="https://api.openai.com/v1",
                        enabled=True,
                    )
                    db.add(prov)
                    await db.flush()
                    vk = VirtualKey(
                        name="b04_app",
                        key_value="sk-b04-test-key",
                        key_masked="sk-b04****",
                        budget_cny=50.0,
                        used_cny=0.0,
                        reserved_cny=5.0,
                        active=True,
                    )
                    db.add(vk)
                    await db.flush()
                    now = datetime.now(timezone.utc)
                    tid = "og_task_b04_race_test"
                    task = GatewayTask(
                        task_id=tid,
                        request_id="req_b04",
                        capability="videos",
                        app_key_id=vk.id,
                        logical_model="b04-video",
                        provider_id=prov.id,
                        provider_name=prov.name,
                        upstream_task_id="up_b04",
                        upstream_poll_method="GET",
                        upstream_poll_url="https://api.openai.com/v1/videos/up_b04",
                        status="running",
                        billing_status="reserved",
                        reserved_cny=5.0,
                        expires_at=now + timedelta(hours=1),
                    )
                    db.add(task)
                    await db.commit()

                    class _FakeResp:
                        status_code = 200
                        text = '{"status":"running","progress":40}'

                        def json(self) -> dict[str, Any]:
                            return {"status": "running", "progress": 40}

                    async def _fake_upstream_request(*_args: Any, **_kwargs: Any) -> _FakeResp:
                        # Simulate concurrent cancel arriving WHILE upstream HTTP poll is in-flight!
                        async with AsyncSessionLocal() as cancel_db:
                            await cancel_gateway_task(cancel_db, tid, is_admin=True, reason="concurrent cancel")
                        return _FakeResp()

                    try:
                        with (
                            patch("app.core.task_service.validate_upstream_base_url_async", new=AsyncMock()),
                            patch("app.core.task_service.get_http_client") as mock_http,
                        ):
                            mock_http.return_value.request = AsyncMock(side_effect=_fake_upstream_request)
                            res = await poll_gateway_task(db, tid, is_admin=True, force_upstream=True)
                        # Must stay canceled, NEVER resurrected back to running!
                        assert res["status"] == "canceled"
                        async with AsyncSessionLocal() as check_db:
                            t_fresh = (
                                await check_db.execute(select(GatewayTask).where(GatewayTask.task_id == tid))
                            ).scalar_one()
                            assert t_fresh.status == "canceled"
                            assert t_fresh.billing_status == "refunded"
                            assert t_fresh.finished_at is not None
                            assert t_fresh.next_poll_at is None
                    finally:
                        async with AsyncSessionLocal() as clean_db:
                            t_del = (
                                await clean_db.execute(select(GatewayTask).where(GatewayTask.task_id == tid))
                            ).scalar_one_or_none()
                            if t_del is not None:
                                await clean_db.delete(t_del)
                            p_del = await clean_db.get(Provider, prov.id)
                            if p_del is not None:
                                await clean_db.delete(p_del)
                            k_del = await clean_db.get(VirtualKey, vk.id)
                            if k_del is not None:
                                await clean_db.delete(k_del)
                            await clean_db.commit()

            asyncio.run(_run())
    finally:
        settings.omnigate_admin_auth_enabled = prev_auth


# ---------------------------------------------------------------------------
# B-05: SemanticCachePlugin checks Provider.region_tag & ProviderModel.free_quota_tokens
# ---------------------------------------------------------------------------
def test_b05_semantic_cache_respects_region_tag_and_stop_on_free_exhausted() -> None:
    prev_auth = settings.omnigate_admin_auth_enabled
    settings.omnigate_admin_auth_enabled = False
    try:
        with TestClient(app):
            async def _run() -> None:
                async with AsyncSessionLocal() as db:
                    p_overseas = Provider(
                        name="b05_overseas_emb",
                        adapter_type="mock",
                        base_url="mock://b05-overseas",
                        region_tag="overseas",
                        enabled=True,
                    )
                    p_cn_exhausted = Provider(
                        name="b05_cn_exhausted_emb",
                        adapter_type="mock",
                        base_url="mock://b05-cn-exhausted",
                        region_tag="cn-mainland",
                        enabled=True,
                    )
                    db.add_all([p_overseas, p_cn_exhausted])
                    await db.flush()
                    pm_overseas = ProviderModel(
                        provider_id=p_overseas.id,
                        model_name="b05-embed-test",
                        upstream_model="b05-embed-test",
                        priority=1,
                        enabled=True,
                    )
                    pm_cn_exhausted = ProviderModel(
                        provider_id=p_cn_exhausted.id,
                        model_name="b05-embed-test",
                        upstream_model="b05-embed-test",
                        priority=2,
                        stop_on_free_exhausted=True,
                        free_quota_tokens=1000,
                        used_free_tokens=1000,
                        is_always_free=False,
                        enabled=True,
                    )
                    db.add_all([pm_overseas, pm_cn_exhausted])
                    await db.commit()

                    try:
                        # App restricted to cn-mainland: overseas provider must be skipped AND exhausted cn model skipped!
                        vk_cn = VirtualKey(
                            name="b05_cn_app",
                            key_value="sk-b05-cn",
                            allowed_regions="cn-mainland",
                        )
                        ctx = PluginContext(api_key="sk-b05-cn", logical_model="chat-fast", messages=[], db=db)
                        ctx.key_record = vk_cn
                        plug = SemanticCachePlugin()
                        vec, norm = await plug._compute_dense_embedding(ctx, "b05-embed-test", "hello semantic cache")
                        assert vec == [] and norm == 0.0

                        # When cn model still has free quota, it IS selected (proving region_tag="cn-mainland" matches!)
                        pm_cn_exhausted.used_free_tokens = 500
                        await db.commit()
                        vec2, norm2 = await plug._compute_dense_embedding(ctx, "b05-embed-test", "hello semantic cache")
                        assert len(vec2) == 32 and norm2 > 0.0
                    finally:
                        await db.delete(p_overseas)
                        await db.delete(p_cn_exhausted)
                        await db.commit()

            asyncio.run(_run())
    finally:
        settings.omnigate_admin_auth_enabled = prev_auth


# ---------------------------------------------------------------------------
# B-06: DataPlaneConfigBundle v1 Redis key patterns match RedisClusterBackend._k()
# ---------------------------------------------------------------------------
def test_b06_dataplane_redis_contract_matches_redis_cluster_backend() -> None:
    assert REDIS_COORDINATION_CONTRACT["concurrency_key_pattern"] == RedisClusterBackend._k("conc", "app:<app_id>")
    assert REDIS_COORDINATION_CONTRACT["budget_inflight_zset_pattern"] == RedisClusterBackend._k("budz", "<scope>")
    assert REDIS_COORDINATION_CONTRACT["budget_inflight_hash_pattern"] == RedisClusterBackend._k("budh", "<scope>")
    assert REDIS_COORDINATION_CONTRACT["budget_inflight_scale"] == 1_000_000
    assert REDIS_COORDINATION_CONTRACT["jwt_revoked_flag_pattern"] == RedisClusterBackend._k(
        "flag", "jwt_revoked:<jti>"
    )


# ---------------------------------------------------------------------------
# B-07: RealtimeWebSocketBillingPlugin never double-bills cached audio tokens
# ---------------------------------------------------------------------------
def test_b07_realtime_ws_billing_does_not_double_bill_cached_audio_tokens() -> None:
    plugin = RealtimeWebSocketBillingPlugin()
    cfg = {
        "price_text_in_per_1m": 100.0,
        "price_text_out_per_1m": 200.0,
        "price_audio_in_per_1m": 1000.0,
        "price_audio_out_per_1m": 2000.0,
        "price_cache_hit_per_1m": 10.0,
    }
    # Case 1: aggregate cached_tokens=800 with text=100, audio=1000 -> 100 cached text + 700 cached audio, 300 billable audio
    res = plugin.calculate(
        billing_mode="realtime_ws",
        config=cfg,
        sources={
            "ws": {
                "input_text_tokens": 100,
                "input_audio_tokens": 1000,
                "cached_tokens": 800,
                "output_text_tokens": 0,
                "output_audio_tokens": 0,
                "duration_sec": 0,
            }
        },
        model_prices={},
    )
    expected = (0 / 1e6) * 100.0 + (800 / 1e6) * 10.0 + (300 / 1e6) * 1000.0  # 0.008 + 0.3 = 0.308
    assert abs(res.base_cost_cny - round(expected, 6)) < 1e-6, f"Got {res.base_cost_cny}, expected {expected}"

    # Case 2: _RealtimeSessionMeter extracts explicit cached_tokens_details
    meter = _RealtimeSessionMeter()
    meter.record_usage_event(
        {
            "input_token_details": {
                "text_tokens": 500,
                "audio_tokens": 1000,
                "cached_tokens": 700,
                "cached_tokens_details": {"text_tokens": 200, "audio_tokens": 500},
            },
            "output_token_details": {"text_tokens": 0, "audio_tokens": 0},
        }
    )
    _, _, _, ws_delta = meter.pop_delta_snapshot(meter.last_billed_at)
    assert ws_delta["cached_text_tokens"] == 200
    assert ws_delta["cached_audio_tokens"] == 500
    res2 = plugin.calculate(
        billing_mode="realtime_ws",
        config=cfg,
        sources={"ws": ws_delta},
        model_prices={},
    )
    expected2 = (300 / 1e6) * 100.0 + (500 / 1e6) * 1000.0 + (700 / 1e6) * 10.0
    assert abs(res2.base_cost_cny - round(expected2, 6)) < 1e-6


# ---------------------------------------------------------------------------
# B-08: Realtime WS cutoff includes reserved_cny, DepartmentBudget & EndUserQuota
# ---------------------------------------------------------------------------
def test_b08_realtime_ws_cutoff_checks_reserved_cny_dept_and_end_user() -> None:
    prev_auth = settings.omnigate_admin_auth_enabled
    settings.omnigate_admin_auth_enabled = False
    try:
        with TestClient(app):
            async def _run() -> None:
                async with AsyncSessionLocal() as db:
                    vk = VirtualKey(
                        name="b08_ws_app",
                        key_value="sk-b08-ws",
                        key_masked="sk-b08****",
                        department="b08_dept",
                        budget_cny=10.0,
                        used_cny=2.0,
                        reserved_cny=8.5,  # used + reserved = 10.5 >= 10.0!
                        active=True,
                    )
                    db.add(vk)
                    await db.commit()
                    await db.refresh(vk)
                    pm = ProviderModel(
                        provider_id=1,
                        model_name="b08-rt",
                        upstream_model="b08-rt",
                        billing_mode="realtime_ws",
                        price_in_per_1m=10.0,
                        price_out_per_1m=20.0,
                    )
                    try:
                        meter = _RealtimeSessionMeter()
                        meter.delta_input_text_tokens = 1000
                        _, exhausted = await _settle_incremental_cost(
                            pm_snapshot=pm,
                            key_id=vk.id,
                            key_budget_cny=10.0,
                            key_department="b08_dept",
                            caller_user="",
                            meter=meter,
                            settle_lock=asyncio.Lock(),
                            check_budget=True,
                        )
                        assert exhausted is True, "Cutoff must trigger when used_cny + reserved_cny >= budget_cny"

                        # Now clear reserved_cny but exhaust DepartmentBudget
                        vk.reserved_cny = 0.0
                        dept = DepartmentBudget(
                            department="b08_dept",
                            budget_cny=5.0,
                            used_cny=5.0,
                            enabled=True,
                        )
                        db.add(dept)
                        await db.commit()

                        meter2 = _RealtimeSessionMeter()
                        meter2.delta_input_text_tokens = 1000
                        _, exhausted_dept = await _settle_incremental_cost(
                            pm_snapshot=pm,
                            key_id=vk.id,
                            key_budget_cny=100.0,
                            key_department="b08_dept",
                            caller_user="",
                            meter=meter2,
                            settle_lock=asyncio.Lock(),
                            check_budget=True,
                        )
                        assert exhausted_dept is True, "Cutoff must trigger on exhausted DepartmentBudget"

                        # Now relax DepartmentBudget but exhaust EndUserQuota
                        dept.budget_cny = 500.0
                        eu = EndUserQuota(
                            user_id="b08_user",
                            daily_budget_cny=1.0,
                            used_daily_cny=1.0,
                            enabled=True,
                        )
                        db.add(eu)
                        await db.commit()

                        meter3 = _RealtimeSessionMeter()
                        meter3.delta_input_text_tokens = 1000
                        _, exhausted_eu = await _settle_incremental_cost(
                            pm_snapshot=pm,
                            key_id=vk.id,
                            key_budget_cny=100.0,
                            key_department="b08_dept",
                            caller_user="b08_user",
                            meter=meter3,
                            settle_lock=asyncio.Lock(),
                            check_budget=True,
                        )
                        assert exhausted_eu is True, "Cutoff must trigger on exhausted EndUserQuota"
                    finally:
                        async with AsyncSessionLocal() as clean_db:
                            for model_cls, col, val in [
                                (EndUserQuota, EndUserQuota.user_id, "b08_user"),
                                (DepartmentBudget, DepartmentBudget.department, "b08_dept"),
                                (VirtualKey, VirtualKey.id, vk.id),
                            ]:
                                row = (await clean_db.execute(select(model_cls).where(col == val))).scalar_one_or_none()
                                if row is not None:
                                    await clean_db.delete(row)
                            await clean_db.commit()

            asyncio.run(_run())
    finally:
        settings.omnigate_admin_auth_enabled = prev_auth


# ---------------------------------------------------------------------------
# B-09: /v1/responses multi-turn tool call translation, dict image_url & streaming tool calls
# ---------------------------------------------------------------------------
def test_b09_responses_api_preserves_multiturn_tools_dict_image_and_stream_tools() -> None:
    req = OpenAIResponsesRequest(
        model="chat-fast",
        input=[
            {
                "role": "user",
                "content": [
                    {"type": "input_text", "text": "describe this"},
                    {"type": "input_image", "image_url": {"url": "https://example.com/a.png", "detail": "high"}},
                ],
            },
            {
                "type": "function_call",
                "call_id": "call_weather_1",
                "name": "get_weather",
                "arguments": '{"city":"Beijing"}',
            },
            {
                "type": "function_call_output",
                "call_id": "call_weather_1",
                "output": '{"temp":22}',
            },
        ],
    )
    msgs, _ = _translate_responses_input(req)
    assert len(msgs) == 3
    assert msgs[0]["content"][1]["image_url"] == {"url": "https://example.com/a.png", "detail": "high"}
    assert msgs[1]["role"] == "assistant"
    assert msgs[1]["tool_calls"][0]["id"] == "call_weather_1"
    assert msgs[1]["tool_calls"][0]["function"]["name"] == "get_weather"
    assert msgs[2] == {"role": "tool", "tool_call_id": "call_weather_1", "content": '{"temp":22}'}


# ---------------------------------------------------------------------------
# B-10: /v1/protocols/{name} SSE unexpected plugin crash records status 500, NOT 200
# ---------------------------------------------------------------------------
def test_b10_custom_protocol_sse_exception_records_500_not_200() -> None:
    class _CrashingStreamProto(BaseInboundProtocolPlugin):
        name = "b10_crashing_proto"
        title = "B10 Crashing Proto"
        endpoints = ["POST /v1/protocols/b10_crashing_proto"]
        streaming_supported = True

        def normalize_request(self, body: dict[str, Any], headers: dict[str, str]):
            return {
                "model": body.get("model", "chat-fast"),
                "messages": [{"role": "user", "content": "hi"}],
                "stream": True,
            }

        def format_response(self, *, request_id: str, model: str, text: str, prompt_tokens: int, completion_tokens: int, tool_calls=None, finish_reason: str = "stop"):
            return {"text": text}

        def format_stream_chunk(self, *, request_id: str, model: str, delta_content: str, delta_reasoning: str = "", tool_calls=None, finish_reason=None):
            raise RuntimeError("boom inside format_stream_chunk")

    prev_auth = settings.omnigate_admin_auth_enabled
    settings.omnigate_admin_auth_enabled = False
    captured_status: list[int] = []
    orig_finalize = None
    try:
        from app.core.kernel import gateway_kernel

        orig_finalize = gateway_kernel.finalize_shielded

        async def _spy_finalize(ctx: PluginContext, *, release_after: bool = True) -> None:
            captured_status.append(ctx.status_code)
            assert "internal_error" in ctx.tags
            await orig_finalize(ctx, release_after=release_after)

        with TestClient(app) as client:
            inbound_protocol_registry.register(_CrashingStreamProto(), external=True)
            key_res = client.post("/api/keys", json={"name": "b10_app", "budget_cny": 10.0, "model_access_mode": "all"})
            raw_key = key_res.json()["key_value"]
            app_id = key_res.json()["id"]
            try:
                with patch.object(gateway_kernel, "finalize_shielded", side_effect=_spy_finalize):
                    resp = client.post(
                        "/v1/protocols/b10_crashing_proto",
                        headers={"Authorization": f"Bearer {raw_key}"},
                        json={"model": "chat-fast", "stream": True},
                    )
                    assert resp.status_code == 200
                    assert "protocol_stream_internal_error" in resp.text
                    assert captured_status == [500], f"Expected status_code=500, got {captured_status}"
            finally:
                client.delete(f"/api/keys/{app_id}")
    finally:
        inbound_protocol_registry.unregister_external()
        settings.omnigate_admin_auth_enabled = prev_auth


# ---------------------------------------------------------------------------
# B-11: Stage 6 external plugin (priority=95) runs AFTER billing_audit (priority=90)
# ---------------------------------------------------------------------------
def test_b11_stage6_external_plugin_runs_after_billing_audit() -> None:
    observed: list[tuple[str, float]] = []

    class _FinOpsWebhookPlugin(BasePlugin):
        name = "b11_finops_post"
        title = "B11 Stage6 FinOps"
        stage = "billing_telemetry"
        phase = "post"
        default_priority = 95
        default_enabled = True
        hooks = ["after_response"]

        async def after_response(self, ctx: PluginContext, config: dict[str, Any]) -> str | None:
            observed.append((self.name, float(ctx.cost_cny)))
            return "recorded"

    plugin_manager.register(_FinOpsWebhookPlugin(), external=True)
    try:
        ctx = PluginContext(api_key="", logical_model="chat-fast", messages=[])
        orig_billing = plugin_manager._plugins["billing_audit"]
        assert orig_billing is not None

        async def _fake_billing_after(c: PluginContext, _cfg: dict[str, Any]) -> str:
            c.cost_cny = 1.2345
            observed.append(("billing_audit", c.cost_cny))
            return "billed"

        with patch.object(orig_billing, "after_response", side_effect=_fake_billing_after):
            asyncio.run(plugin_manager.run_after_response(ctx))

        names = [n for n, _ in observed]
        assert "billing_audit" in names and "b11_finops_post" in names
        assert names.index("billing_audit") < names.index("b11_finops_post")
        finops_cost = dict(observed)["b11_finops_post"]
        assert abs(finops_cost - 1.2345) < 1e-6
    finally:
        plugin_manager.unregister_external()


# ---------------------------------------------------------------------------
# F-05 & F-09 backend contracts: relational.detail + per-item can_review_this
# ---------------------------------------------------------------------------
def test_f05_and_f09_backend_contracts() -> None:
    prev_auth = settings.omnigate_admin_auth_enabled
    settings.omnigate_admin_auth_enabled = False
    try:
        with TestClient(app) as client:
            st = client.get("/api/maintenance/storage-info")
            assert st.status_code == 200
            rel = st.json()["log_storage"]["relational"]
            assert rel["ok"] is True
            assert isinstance(rel.get("detail"), str) and len(rel["detail"]) > 0

            ap = client.get("/api/approvals")
            assert ap.status_code == 200
            body = ap.json()
            assert "items" in body and "can_review" in body
            for item in body["items"]:
                assert "can_review_this" in item
    finally:
        settings.omnigate_admin_auth_enabled = prev_auth
