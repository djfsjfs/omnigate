from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import httpx
import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from app.api.admin import _mask_app_key, _validate_external_plugin_ast
from app.core.billing_rules import (
    BaseBillingRulePlugin,
    billing_rule_registry,
    eval_billing_formula,
    register_billing_rule_plugin,
)
from app.core.circuit_breaker import CircuitBreakerRegistry
from app.core.protocol_translators import (
    gemini_to_openai_request,
    openai_result_to_gemini_response,
    openai_to_bedrock_converse_payload,
)
from app.core.providers import provider_registry
from app.core.storage import RedisRateLimitBackend
from app.main import app


def test_b4_redis_cluster_key_uses_same_slot_for_empty_bucket() -> None:
    k_rpm = RedisRateLimitBackend._cluster_key("rpm", "app:42::model::gpt-4", fallback_tag_bucket="app:42::model::gpt-4")
    k_tpm = RedisRateLimitBackend._cluster_key("tpm", "", fallback_tag_bucket="app:42::model::gpt-4")
    assert "{app:42}" in k_rpm
    assert "{app:42}" in k_tpm
    assert "_noop_tpm" in k_tpm
    k_rpm2 = RedisRateLimitBackend._cluster_key("rpm", "", fallback_tag_bucket="app:42")
    k_tpm2 = RedisRateLimitBackend._cluster_key("tpm", "app:42", fallback_tag_bucket="app:42")
    assert "{app:42}" in k_rpm2 and "_noop_rpm" in k_rpm2
    assert "{app:42}" in k_tpm2


def test_b5_azure_embeddings_endpoint_uses_upstream_deployment() -> None:
    adapter = provider_registry.get("azure_openai")
    prov = SimpleNamespace(
        base_url="https://my-res.openai.azure.com",
        api_version="2024-06-01",
        adapter_type="azure_openai",
    )
    ep = adapter.embeddings_endpoint(prov, "my-embed-deploy")
    assert "/openai/deployments/my-embed-deploy/embeddings" in ep
    assert "/deployments/default/" not in ep


def test_b6_b7_b8_gemini_and_bedrock_translator_fixes() -> None:
    # B6: Gemini intermediate streaming chunk omits finishReason
    chunk = openai_result_to_gemini_response(
        text="hello", prompt_tokens=1, completion_tokens=1, model="gemini-2.0-flash", finish_reason=None
    )
    assert "finishReason" not in chunk["candidates"][0]
    final_chunk = openai_result_to_gemini_response(
        text="", prompt_tokens=1, completion_tokens=2, model="gemini-2.0-flash", finish_reason="stop"
    )
    assert final_chunk["candidates"][0]["finishReason"] == "STOP"

    # B7: Gemini multi-turn functionCall / functionResponse preserves matching IDs via FIFO queue
    msgs, _, _, _ = gemini_to_openai_request(
        {
            "contents": [
                {"role": "user", "parts": [{"text": "check weather"}]},
                {
                    "role": "model",
                    "parts": [
                        {"functionCall": {"name": "get_weather", "args": {"city": "Beijing"}}},
                        {"functionCall": {"name": "get_weather", "args": {"city": "Shanghai"}}},
                    ],
                },
                {
                    "role": "user",
                    "parts": [
                        {"functionResponse": {"name": "get_weather", "response": {"temp": 20}}},
                        {"functionResponse": {"name": "get_weather", "response": {"temp": 25}}},
                    ],
                },
            ]
        },
    )
    tc_ids = [tc["id"] for tc in msgs[1]["tool_calls"]]
    assert len(tc_ids) == 2 and tc_ids[0] != tc_ids[1]
    assert msgs[2]["role"] == "tool" and msgs[2]["tool_call_id"] == tc_ids[0]
    assert msgs[3]["role"] == "tool" and msgs[3]["tool_call_id"] == tc_ids[1]

    # B8: Bedrock Converse merges consecutive tool results into a single user turn and handles list system prompts
    bedrock = openai_to_bedrock_converse_payload(
        [
            {"role": "system", "content": [{"type": "text", "text": "You are helpful."}]},
            {"role": "user", "content": "Run two tools"},
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {"id": "call_1", "type": "function", "function": {"name": "f1", "arguments": "{}"}},
                    {"id": "call_2", "type": "function", "function": {"name": "f2", "arguments": "{}"}},
                ],
            },
            {"role": "tool", "tool_call_id": "call_1", "content": '{"ok":1}'},
            {"role": "tool", "tool_call_id": "call_2", "content": '{"ok":2}'},
        ]
    )
    assert bedrock["system"] == [{"text": "You are helpful."}]
    # user -> assistant -> merged single user turn with 2 toolResult blocks
    assert len(bedrock["messages"]) == 3
    assert bedrock["messages"][2]["role"] == "user"
    assert len(bedrock["messages"][2]["content"]) == 2


def test_b13_b14_b15_plugin_ast_and_billing_safety() -> None:
    # B14: External plugin AST allows app.core.billing_rules and blocks import app.config / import app
    _validate_external_plugin_ast(
        "from app.core.billing_rules import BaseBillingRulePlugin, register_billing_rule_plugin\n",
        "ok_billing.py",
    )
    with pytest.raises(HTTPException) as exc1:
        _validate_external_plugin_ast("import app.config\n", "bad_import.py")
    assert exc1.value.status_code == 400

    with pytest.raises(HTTPException) as exc2:
        _validate_external_plugin_ast("import app\n", "bad_root.py")
    assert exc2.value.status_code == 400

    # B13: Cannot overwrite built-in billing rule plugin
    class _FakePlugin(BaseBillingRulePlugin):
        name = "tiered_matrix"
        title = "hijack"

        def calculate(self, *, config, metrics, ctx):
            return 0.0, {}

    with pytest.raises(ValueError):
        register_billing_rule_plugin(_FakePlugin(), external=True)

    # Custom external plugin registers and unregisters cleanly
    class _CustomPlugin(BaseBillingRulePlugin):
        name = "unit_test_custom_billing_b13"
        title = "test"

        def calculate(self, *, config, metrics, ctx):
            return 1.23, {}

    register_billing_rule_plugin(_CustomPlugin(), external=True)
    assert billing_rule_registry.get("unit_test_custom_billing_b13") is not None
    billing_rule_registry.unregister_external()
    assert billing_rule_registry.get("unit_test_custom_billing_b13") is None

    # B15: Formula evaluator rejects overflow / complex pow cleanly with ValueError
    with pytest.raises(ValueError):
        eval_billing_formula("(-1) ** 0.5", {})
    with pytest.raises(ValueError):
        eval_billing_formula("10.0 ** 500", {})


def test_b18_circuit_breaker_cluster_success_respects_manual_open() -> None:
    reg = CircuitBreakerRegistry()
    reg.force_open("prov:1:key:1")
    reg.apply_cluster_event({"action": "success", "channel": "prov:1:key:1"})
    assert reg.can_select("prov:1:key:1") is False
    reg.apply_cluster_event({"action": "force_close", "channel": "prov:1:key:1"})
    assert reg.can_select("prov:1:key:1") is True


def test_b20_mask_app_key_is_idempotent() -> None:
    already_masked = "sk-omni-••••abcd"
    assert _mask_app_key(already_masked) == already_masked
    assert _mask_app_key("anonymous") == "anonymous"


def test_b11_audio_transcriptions_malformed_json_and_base64_return_400() -> None:
    from app.config import settings

    prev_auth = settings.omnigate_admin_auth_enabled
    settings.omnigate_admin_auth_enabled = False
    try:
        with TestClient(app) as client:
            k_res = client.post("/api/keys", json={"name": "b11-audio-app", "budget_cny": 10.0})
            assert k_res.status_code == 200
            app_key = k_res.json()["plain_key"]
            r1 = client.post(
                "/v1/audio/transcriptions",
                content=b"{not-valid-json",
                headers={"Content-Type": "application/json", "Authorization": f"Bearer {app_key}"},
            )
            assert r1.status_code == 400
            r2 = client.post(
                "/v1/audio/transcriptions",
                json={"model": "chat-fast", "file_base64": "!!!not-base64!!!"},
                headers={"Authorization": f"Bearer {app_key}"},
            )
            assert r2.status_code == 400
    finally:
        settings.omnigate_admin_auth_enabled = prev_auth


def test_b1_b3_realtime_ws_records_metrics_and_closes_promptly() -> None:
    from app.config import settings
    from app.core.metrics import metrics_collector

    prev_auth = settings.omnigate_admin_auth_enabled
    settings.omnigate_admin_auth_enabled = False
    try:
        with TestClient(app) as client:
            provs = client.get("/api/providers").json()
            mock_prov = next(p for p in provs if p["adapter_type"] == "mock")
            model_name = "rt-b1-b3-metrics-test"
            client.post(
                "/api/models",
                json={
                    "provider_id": mock_prov["id"],
                    "model_name": model_name,
                    "upstream_model": model_name,
                    "billing_mode": "realtime_ws",
                    "billing_config": {"price_text_in_per_1m": 10, "price_text_out_per_1m": 20},
                },
            )
            k_res = client.post("/api/keys", json={"name": "b1-rt-app", "budget_cny": 50.0})
            app_key = k_res.json()["plain_key"]

            with client.websocket_connect(
                f"/v1/realtime?model={model_name}",
                headers={"Authorization": f"Bearer {app_key}"},
            ) as ws:
                ev1 = ws.receive_json()
                assert ev1["type"] == "session.created"
                ws.send_json({"type": "response.create", "response": {"modalities": ["text"]}})
                seen_done = False
                for _ in range(10):
                    ev = ws.receive_json()
                    if ev.get("type") == "response.done":
                        seen_done = True
                        break
                assert seen_done is True

            import time

            prom_text = ""
            for _ in range(25):
                prom_text = metrics_collector.render_prometheus()
                if model_name in prom_text:
                    break
                time.sleep(0.05)
            assert model_name in prom_text
    finally:
        settings.omnigate_admin_auth_enabled = prev_auth
