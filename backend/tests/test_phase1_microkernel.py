from __future__ import annotations

from pathlib import Path
import pytest
from fastapi.testclient import TestClient

from app.api.admin import _validate_external_plugin_ast
from app.config import settings
from app.core.fast_json import fast_dumps, fast_loads
from app.core.plugin_engine import PIPELINE_STAGES, PluginContext, plugin_manager
from app.core.plugin_loader import load_external_plugins
from app.core.protocol_plugins import (
    BaseInboundProtocolPlugin,
    inbound_protocol_registry,
    register_inbound_protocol_plugin,
)
from app.core.tokenizer import estimate_messages_tokens, estimate_tokens
from app.main import app
from app.plugins.output_guard import OutputGuardPlugin


def test_phase1_six_stage_microkernel_locked_order_and_api_bounds() -> None:
    assert len(PIPELINE_STAGES) == 6
    assert [s.id for s in PIPELINE_STAGES] == [
        "auth_quota",
        "rate_guard",
        "cache",
        "route_upstream",
        "stream_filter",
        "billing_telemetry",
    ]

    prev_auth = settings.omnigate_admin_auth_enabled
    settings.omnigate_admin_auth_enabled = False
    try:
        with TestClient(app) as client:
            # 1. Health exposes kernel invariants
            h = client.get("/health").json()
            assert h["kernel"]["pipeline_stages"] == 6
            assert "locked_6_stage_order" in h["kernel"]["invariants"]

            # 2. /api/plugins/stages returns 6 stages
            st_res = client.get("/api/plugins/stages")
            assert st_res.status_code == 200
            assert len(st_res.json()["stages"]) == 6

            # 3. /api/plugins includes stage metadata & kernel_invariant flag, and all 15 built-ins declare explicit stage
            plugs = client.get("/api/plugins").json()
            by_name = {p["name"]: p for p in plugs}
            assert by_name["auth_quota"]["stage"] == "auth_quota"
            assert by_name["auth_quota"]["kernel_invariant"] is True
            assert by_name["pii_guard"]["stage"] == "rate_guard"
            assert by_name["response_cache"]["stage"] == "cache"
            assert by_name["billing_audit"]["stage"] == "billing_telemetry"
            assert by_name["billing_audit"]["kernel_invariant"] is True
            for p_obj in plugin_manager.all_plugins():
                if not plugin_manager.is_external(p_obj.name):
                    assert p_obj.stage in {s.id for s in PIPELINE_STAGES}, f"{p_obj.name} missing explicit stage"

            # 4. Cross-stage priority tampering rejected with 400; in-stage update accepted
            bad_res = client.patch("/api/plugins/response_cache", json={"priority": 20})
            assert bad_res.status_code == 400
            assert "安全契约校验" in bad_res.json()["detail"]

            ok_res = client.patch("/api/plugins/response_cache", json={"priority": 41})
            assert ok_res.status_code == 200
            # Restore original priority
            client.patch("/api/plugins/response_cache", json={"priority": 40})

            # 5. Even if raw in-memory priorities are forcibly inverted, stage_order locks execution order!
            orig_rc_prio = plugin_manager._global_configs["response_cache"]["priority"]
            orig_pii_prio = plugin_manager._global_configs["pii_guard"]["priority"]
            try:
                plugin_manager._global_configs["response_cache"]["priority"] = 1
                plugin_manager._global_configs["pii_guard"]["priority"] = 99
                ordered_names = [r.plugin.name for r in plugin_manager.resolve_all(None)]
                assert ordered_names.index("auth_quota") < ordered_names.index("pii_guard")
                assert ordered_names.index("pii_guard") < ordered_names.index("response_cache")
                assert ordered_names.index("response_cache") < ordered_names.index("router_fallback")
                assert ordered_names.index("output_guard") < ordered_names.index("billing_audit")
            finally:
                plugin_manager._global_configs["response_cache"]["priority"] = orig_rc_prio
                plugin_manager._global_configs["pii_guard"]["priority"] = orig_pii_prio
    finally:
        settings.omnigate_admin_auth_enabled = prev_auth


def test_phase1_pluggable_inbound_protocol_registry_and_custom_dispatch(tmp_path: Path) -> None:
    # AST guard allows app.core.protocol_plugins
    _validate_external_plugin_ast(
        "from app.core.protocol_plugins import BaseInboundProtocolPlugin, register_inbound_protocol_plugin\n",
        "custom_proto.py",
    )

    # Cannot overwrite built-in protocol
    class _HijackProto(BaseInboundProtocolPlugin):
        name = "openai_chat"
        title = "hijack"

    with pytest.raises(ValueError):
        register_inbound_protocol_plugin(_HijackProto(), external=True)

    # Hot-load external protocol plugin from tmp_path and dispatch live request through 6-stage kernel
    ext_file = tmp_path / "acme_custom_protocol.py"
    ext_file.write_text(
        '''
from app.core.protocol_plugins import BaseInboundProtocolPlugin

class AcmeCustomProtocol(BaseInboundProtocolPlugin):
    name = "acme_vendor_v1"
    title = "Acme 私有协议 v1"
    protocol_family = "custom"
    streaming_supported = True
    description = "演示通过外部插件扩展非标入站协议（含 SSE 流式）"

    def normalize_request(self, body, headers):
        return {
            "model": body.get("target_model", "chat-fast"),
            "messages": [{"role": "user", "content": str(body.get("query", ""))}],
            "stream": bool(body.get("stream", False)),
        }

    def format_response(self, **kw):
        return {
            "acme_ok": True,
            "req_id": kw["request_id"],
            "answer": kw["content"],
            "tokens": kw["prompt_tokens"] + kw["completion_tokens"],
        }

    def format_stream_chunk(self, **kw):
        return {
            "acme_stream": True,
            "delta": kw["delta_content"],
            "done": bool(kw.get("finish_reason")),
        }
''',
        encoding="utf-8",
    )

    prev_auth = settings.omnigate_admin_auth_enabled
    settings.omnigate_admin_auth_enabled = False
    try:
        with TestClient(app) as client:
            res_load = load_external_plugins(tmp_path)
            assert not res_load["errors"]
            assert any(item["kind"] == "inbound_protocol_plugin" and item["name"] == "acme_vendor_v1" for item in res_load["loaded"])

            protos = client.get("/api/protocols").json()["protocols"]
            assert any(p["name"] == "openai_chat" and not p["is_external"] for p in protos)
            assert any(p["name"] == "openai_videos_async" and not p["is_external"] for p in protos)
            assert any(p["name"] == "acme_vendor_v1" and p["is_external"] for p in protos)

            k_res = client.post("/api/keys", json={"name": "proto-test-app", "budget_cny": 20.0})
            app_key = k_res.json()["plain_key"]

            # Unknown protocol returns 404
            r404 = client.post(
                "/v1/protocols/nonexistent_proto",
                json={"query": "hi"},
                headers={"Authorization": f"Bearer {app_key}"},
            )
            assert r404.status_code == 404

            # Valid custom protocol runs full 6-stage pipeline and returns custom JSON shape
            r_ok = client.post(
                "/v1/protocols/acme_vendor_v1",
                json={"target_model": "chat-fast", "query": "你好，测试私有协议"},
                headers={"Authorization": f"Bearer {app_key}"},
            )
            assert r_ok.status_code == 200
            data = r_ok.json()
            assert data["acme_ok"] is True
            assert data["answer"]
            assert data["tokens"] > 0

            # Streaming SSE dispatch for custom protocol plugin
            r_sse = client.post(
                "/v1/protocols/acme_vendor_v1",
                json={"target_model": "chat-fast", "query": "你好，测试私有流式协议", "stream": True},
                headers={"Authorization": f"Bearer {app_key}"},
            )
            assert r_sse.status_code == 200
            assert "text/event-stream" in r_sse.headers.get("content-type", "")
            assert '"acme_stream":true' in r_sse.text.replace(" ", "")
            assert "data: [DONE]" in r_sse.text
    finally:
        inbound_protocol_registry.unregister_external()
        settings.omnigate_admin_auth_enabled = prev_auth


def test_phase1_hot_path_json_tokenizer_and_output_guard() -> None:
    obj = {"id": "req_1", "msg": "中文测试", "nested": {"ok": True, "n": 42}}
    raw = fast_dumps(obj)
    assert fast_loads(raw) == obj

    assert estimate_tokens("hello world") >= 2
    assert estimate_tokens("你好世界，欢迎使用网关") >= 5
    assert estimate_messages_tokens([{"role": "user", "content": [{"type": "text", "text": "hi"}, {"type": "image_url", "image_url": {"url": "x"}}]}]) >= 90

    og = OutputGuardPlugin()
    ctx = PluginContext(api_key="k", logical_model="chat-fast", messages=[])
    out = og._scrub_text(
        ctx,
        "内部绝密计划与绝密不可外泄，以及 sk-proj-abcdefghijklmnopqrstuvwxyz123456",
        {"redact_secrets": True, "action": "redact", "forbidden_words": ["绝密", "内部绝密计划"], "replacement": "[MASK]"},
    )
    assert "内部绝密计划" not in out
    assert "绝密" not in out
    assert "[REDACTED_SECRET]" in out
    assert ctx.output_guard_hit is True


def test_phase1_dataplane_contract_v1_snapshot() -> None:
    prev_auth = settings.omnigate_admin_auth_enabled
    settings.omnigate_admin_auth_enabled = False
    try:
        with TestClient(app) as client:
            r1 = client.get("/api/dataplane/contract")
            assert r1.status_code == 200
            snap = r1.json()
            assert snap["contract_version"] == "1.0.0"
            assert len(snap["revision"]) == 16
            assert len(snap["pipeline_stages"]) == 6
            assert snap["redis_contract"]["pubsub_channel"] == "omnigate:cluster:events"
            assert snap["async_tasks_contract"]["ledger_table"] == "gateway_tasks"
            assert snap["models"]
            sample_m = snap["models"][0]
            assert "execution_mode" in sample_m
            assert "execution_config" in sample_m
            assert "upstream_endpoint_override" in sample_m
            assert "free_quota_tokens" in sample_m
            assert "json_engine" in snap["runtime"]
            assert "tokenizer_engine" in snap["runtime"]
            assert snap["apps"]
            # Ensure no raw plaintext key leaks into the data-plane contract
            for app_row in snap["apps"]:
                assert "plain_key" not in app_row
                assert "key_hash" in app_row
            # Second call with no config mutations yields identical revision hash
            r2 = client.get("/api/dataplane/contract")
            assert r2.json()["revision"] == snap["revision"]

            # P1-22: Verify secret safety — no plaintext app key or provider API secret leaks anywhere in contract
            created_app = client.post("/api/keys", json={"name": "contract-sec-app", "budget_cny": 10.0}).json()
            plain_secret = created_app["plain_key"]
            r3 = client.get("/api/dataplane/contract")
            snap3 = r3.json()
            assert snap3["revision"] != snap["revision"]
            assert plain_secret not in fast_dumps(snap3)
            # Clean up created app
            client.delete(f"/api/keys/{created_app['id']}")
    finally:
        settings.omnigate_admin_auth_enabled = prev_auth


@pytest.mark.asyncio
async def test_phase1_kernel_invariants_zero_slot_leak_on_error_and_499_disconnect() -> None:
    """P1-21: Verify concurrency slots & inflight budget never leak on pre-error, overflow 429, or 499 disconnect."""
    import asyncio
    import httpx
    from app.core.concurrency import concurrency_limiter
    from app.core.kernel import gateway_kernel

    prev_auth = settings.omnigate_admin_auth_enabled
    settings.omnigate_admin_auth_enabled = False
    try:
        async with app.router.lifespan_context(app):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                kr = await client.post(
                    "/api/keys",
                    json={"name": "p1-21-invariant-app", "budget_cny": 20.0, "max_concurrency": 2},
                )
                assert kr.status_code == 200
                app_id = kr.json()["id"]
                app_key = kr.json()["plain_key"]
                headers = {"Authorization": f"Bearer {app_key}"}

                # 1. Pre-request failure (unknown model 404 / blocked) must release concurrency slot to 0
                r_bad = await client.post(
                    "/v1/chat/completions",
                    json={"model": "nonexistent-model-xyz", "messages": [{"role": "user", "content": "hi"}]},
                    headers=headers,
                )
                assert r_bad.status_code in {400, 404, 503}
                assert concurrency_limiter.get_active(app_id) == 0

                # 2. Simulated SSE early disconnect (client closes after reading first chunk -> 499)
                async with client.stream(
                    "POST",
                    "/v1/chat/completions",
                    json={
                        "model": "chat-fast",
                        "messages": [{"role": "user", "content": "请写一段包含很多文字的回复用于测试中途断开"}],
                        "stream": True,
                    },
                    headers=headers,
                ) as resp:
                    assert resp.status_code == 200
                    async for line in resp.aiter_lines():
                        if line.startswith("data:"):
                            break  # Abruptly disconnect mid-stream

                await gateway_kernel.drain_detached_tasks(timeout_sec=3.0)
                assert concurrency_limiter.get_active(app_id) == 0
                assert gateway_kernel.status_snapshot()["pending_finalize_tasks"] == 0

                # 3. Concurrent burst completes cleanly with zero slot leaks
                async def _hit(idx: int) -> int:
                    r = await client.post(
                        "/v1/chat/completions",
                        json={"model": "chat-fast", "messages": [{"role": "user", "content": f"burst-{idx}"}]},
                        headers=headers,
                    )
                    return r.status_code

                codes = await asyncio.gather(*(_hit(i) for i in range(6)))
                assert any(c == 200 for c in codes)
                await gateway_kernel.drain_detached_tasks(timeout_sec=3.0)
                assert concurrency_limiter.get_active(app_id) == 0
                await client.delete(f"/api/keys/{app_id}")
    finally:
        settings.omnigate_admin_auth_enabled = prev_auth
