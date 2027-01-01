from __future__ import annotations

import base64
import json
import struct
import time
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient
import pytest

from app.config import settings
from app.core.billing_rules import (
    billing_rule_registry,
    eval_billing_formula,
    extract_billing_metrics,
    parse_wav_duration_sec,
    validate_billing_formula,
)
from app.core.plugin_loader import load_external_plugins
from app.main import app


def _make_wav_bytes(duration_sec: float, sample_rate: int = 8000) -> bytes:
    """Build a valid PCM8 mono WAV file of exact `duration_sec` seconds."""
    num_samples = max(1, int(round(duration_sec * sample_rate)))
    data = bytes([128] * num_samples)
    header = struct.pack(
        "<4sI4s4sIHHIIHH4sI",
        b"RIFF",
        36 + len(data),
        b"WAVE",
        b"fmt ",
        16,
        1,
        1,
        sample_rate,
        sample_rate,
        1,
        8,
        b"data",
        len(data),
    )
    return header + data


@pytest.fixture()
def client():
    orig_auth = settings.omnigate_admin_auth_enabled
    settings.omnigate_admin_auth_enabled = False
    try:
        with TestClient(app) as tc:
            yield tc
    finally:
        settings.omnigate_admin_auth_enabled = orig_auth


def _get_mock_provider_id(client: TestClient) -> int:
    providers = client.get("/api/providers").json()
    mock_p = next((p for p in providers if p["adapter_type"] == "mock"), None)
    assert mock_p is not None
    return int(mock_p["id"])


def _create_app_key(client: TestClient, name: str, budget_cny: float = 50.0, max_concurrency: int = 0) -> dict[str, Any]:
    res = client.post(
        "/api/keys",
        json={
            "name": name,
            "budget_cny": budget_cny,
            "max_concurrency": max_concurrency,
            "model_access_mode": "all",
        },
    )
    assert res.status_code == 200, res.text
    return res.json()


# ==================== 1. UNIT TESTS: SAFE AST FORMULA & EXTRACTORS ====================


def test_safe_formula_valid_and_injection_blocked():
    # Valid arithmetic + functions + conditional expression
    val = eval_billing_formula(
        "base_fee + duration_sec * (0.24 if resolution == '1080p' else 0.12) + round((video_tokens / 1000000) * 20, 4)",
        {"base_fee": 0.05, "duration_sec": 5, "resolution": "1080p", "video_tokens": 250_000},
    )
    # 0.05 + 5*0.24 + 5.0 = 6.25
    assert abs(val - 6.25) < 1e-6

    # Security: block code execution, attribute traversal, lambdas, huge exponents
    dangerous_formulas = [
        "__import__('os').system('echo pwned')",
        "(1).__class__.__base__.__subclasses__()",
        "(lambda x: x)(1)",
        "[x for x in range(10)]",
        "open('/etc/passwd')",
        "_secret + 1",
    ]
    for bad in dangerous_formulas:
        with pytest.raises(ValueError):
            validate_billing_formula(bad)

    with pytest.raises(ValueError):
        eval_billing_formula("2 ** 100", {})


def test_declarative_extractors_and_wav_duration_parser():
    sources = {
        "request": {"resolution": "1080P", "input": "你好OmniGate", "n": 2},
        "response": {"data": [{"b64": "a"}, {"b64": "b"}, {"b64": "c"}], "usage": {"video_tokens": "150000"}},
        "ws": {"audio_in_sec": 12.5},
        "ctx": {"duration_sec": 9.2},
    }
    extractors = {
        "image_count": ["response.data|len", "request.n|int", 1],
        "resolution": ["response.resolution|lower", "request.resolution|lower", "720p"],
        "char_count": ["request.input|len", 0],
        "video_tokens": ["response.usage.video_tokens|int", 0],
        "duration_sec": ["response.duration|float", "ctx.duration_sec|float", 0.0],
        "fallback_field": ["response.nonexistent", "default_tier"],
    }
    extracted = extract_billing_metrics(extractors, sources)
    assert extracted["image_count"] == 3
    assert extracted["resolution"] == "1080p"
    assert extracted["char_count"] == len("你好OmniGate")
    assert extracted["video_tokens"] == 150000
    assert extracted["duration_sec"] == 9.2
    assert extracted["fallback_field"] == "default_tier"

    wav_30s = _make_wav_bytes(30.0)
    parsed = parse_wav_duration_sec(wav_30s)
    assert parsed is not None and abs(parsed - 30.0) < 0.01


# ==================== 2. ADMIN API: PLUGINS, SIMULATOR & VALIDATION ====================


def test_billing_rule_plugins_and_tencent_video_simulation(client: TestClient):
    res = client.get("/api/billing-rules/plugins")
    assert res.status_code == 200
    data = res.json()
    plugin_names = {p["name"] for p in data["plugins"]}
    assert {"standard_multimodal", "tiered_matrix", "custom_formula", "realtime_ws"}.issubset(plugin_names)

    preset = next(p for p in data["presets"] if p["id"] == "tencent_video_res_token")
    # Simulate 1080p + 5s + 250,000 video_tokens -> base = 0.05 + 5*0.24 + 0.25*36 = 0.05 + 1.2 + 9.0 = 10.25
    sim_1080 = client.post(
        "/api/billing-rules/simulate",
        json={
            "billing_mode": preset["billing_mode"],
            "billing_config": preset["billing_config"],
            "discount_rate": 1.0,
            "request": {"resolution": "1080p", "duration": 5},
            "response": {"video_meta": {"resolution": "1080p", "duration": 5}, "usage": {"video_tokens": 250000}},
        },
    )
    assert sim_1080.status_code == 200, sim_1080.text
    s1080 = sim_1080.json()
    assert s1080["matched_tier"] == "1080p"
    assert abs(s1080["cost_cny"] - 10.25) < 1e-6

    # Simulate 720p + 5s + 250,000 video_tokens with 50% off-peak discount -> base = 0 + 5*0.12 + 0.25*18 = 5.10 -> off-peak = 2.55
    sim_720 = client.post(
        "/api/billing-rules/simulate",
        json={
            "billing_mode": preset["billing_mode"],
            "billing_config": preset["billing_config"],
            "discount_rate": 1.0,
            "off_peak_enabled": True,
            "off_peak_discount": 0.5,
            "simulate_off_peak": True,
            "request": {"resolution": "720p", "duration": 5},
            "response": {"video_meta": {"resolution": "720p", "duration": 5}, "usage": {"video_tokens": 250000}},
        },
    )
    assert sim_720.status_code == 200, sim_720.text
    s720 = sim_720.json()
    assert s720["matched_tier"] == "720p"
    assert s720["in_off_peak"] is True
    assert abs(s720["base_cost_cny"] - 5.10) < 1e-6
    assert abs(s720["cost_cny"] - 2.55) < 1e-6


def test_model_save_rejects_invalid_billing_formula_and_unknown_plugin(client: TestClient):
    pid = _get_mock_provider_id(client)
    bad1 = client.post(
        "/api/models",
        json={
            "provider_id": pid,
            "model_name": f"bad-formula-{int(time.time() * 1000)}",
            "billing_mode": "custom_formula",
            "billing_config": {"formula": "__import__('os').system('id')"},
        },
    )
    assert bad1.status_code == 400

    bad2 = client.post(
        "/api/models",
        json={
            "provider_id": pid,
            "model_name": f"bad-plugin-{int(time.time() * 1000)}",
            "billing_mode": "plugin",
            "billing_config": {"plugin": "nonexistent_billing_plugin"},
        },
    )
    assert bad2.status_code == 400


def test_hot_reloaded_external_billing_rule_plugin(client: TestClient, tmp_path: Path):
    ext_plugin_code = """
from app.core.billing_rules import BaseBillingRulePlugin, BillingRuleResult, extract_billing_metrics

class TencentCustomVipBilling(BaseBillingRulePlugin):
    name = "test_tencent_vip_rule"
    title = "测试外部热加载腾讯VIP计费插件"
    description = "按分辨率和帧率组合计算视频费用"
    supported_modes = ["plugin"]

    def calculate(self, *, billing_mode, config, sources, model_prices):
        metrics = extract_billing_metrics(
            {
                "resolution": ["response.resolution|lower", "request.resolution|lower", "720p"],
                "fps": ["request.fps|int", 24],
                "seconds": ["response.duration|float", "request.duration|float", 5.0],
            },
            sources,
        )
        res_rate = float(config.get("rate_1080p", 0.30)) if metrics["resolution"] == "1080p" else float(config.get("rate_720p", 0.15))
        fps_mult = 1.5 if int(metrics["fps"]) >= 60 else 1.0
        cost = round(float(metrics["seconds"]) * res_rate * fps_mult, 6)
        return BillingRuleResult(
            base_cost_cny=cost,
            plugin_name=self.name,
            billing_mode=billing_mode,
            extracted_metrics=metrics,
            matched_tier=f"{metrics['resolution']}@{metrics['fps']}fps",
            formula_used="seconds * res_rate * fps_mult",
            detail=f"外部插件计费 {metrics['resolution']}@{metrics['fps']}fps -> ¥{cost:.6f}",
        )
"""
    (tmp_path / "ext_tencent_vip.py").write_text(ext_plugin_code, encoding="utf-8")
    try:
        res_load = load_external_plugins(tmp_path)
        assert not res_load["errors"], res_load["errors"]
        assert any(item["name"] == "test_tencent_vip_rule" for item in res_load["loaded"])

        # Visible in /api/billing-rules/plugins
        plug_list = client.get("/api/billing-rules/plugins").json()["plugins"]
        ext_entry = next((p for p in plug_list if p["name"] == "test_tencent_vip_rule"), None)
        assert ext_entry is not None and ext_entry["external"] is True

        # Simulate with 1080p @ 60fps for 10 seconds -> 10 * 0.40 * 1.5 = 6.00
        sim = client.post(
            "/api/billing-rules/simulate",
            json={
                "billing_mode": "plugin",
                "billing_config": {"plugin": "test_tencent_vip_rule", "rate_1080p": 0.40, "rate_720p": 0.20},
                "request": {"resolution": "1080p", "fps": 60, "duration": 10},
            },
        )
        assert sim.status_code == 200, sim.text
        body = sim.json()
        assert body["plugin_name"] == "test_tencent_vip_rule"
        assert body["matched_tier"] == "1080p@60fps"
        assert abs(body["cost_cny"] - 6.0) < 1e-6
    finally:
        # Cleanly restore default external plugins
        load_external_plugins()
        assert billing_rule_registry.get("test_tencent_vip_rule") is None


# ==================== 3. END-TO-END MULTIMODAL BILLING (IMAGE / TTS / STT) ====================


def test_multimodal_e2e_image_tts_stt_exact_billing(client: TestClient):
    pid = _get_mock_provider_id(client)
    ts = int(time.time() * 1000)

    # Create 4 multimodal models on mock provider
    img_flat_model = f"img-flat-{ts}"
    img_matrix_model = f"img-matrix-{ts}"
    tts_model = f"tts-chars-{ts}"
    stt_model = f"stt-min-{ts}"

    r1 = client.post(
        "/api/models",
        json={
            "provider_id": pid,
            "model_name": img_flat_model,
            "billing_mode": "per_image",
            "billing_config": {"unit_price": 0.25},
        },
    )
    assert r1.status_code == 200, r1.text

    r2 = client.post(
        "/api/models",
        json={
            "provider_id": pid,
            "model_name": img_matrix_model,
            "billing_mode": "tiered_matrix",
            "billing_config": {
                "tier_fields": ["resolution", "quality"],
                "tier_separator": ":",
                "default_tier": "1024x1024:standard",
                "tiers": {
                    "1024x1024:standard": {"unit_price": 0.20},
                    "1024x1024:hd": {"unit_price": 0.55},
                },
                "formula": "image_count * unit_price",
            },
        },
    )
    assert r2.status_code == 200, r2.text

    r3 = client.post(
        "/api/models",
        json={
            "provider_id": pid,
            "model_name": tts_model,
            "billing_mode": "per_10k_chars",
            "billing_config": {"unit_price": 2.0},
        },
    )
    assert r3.status_code == 200, r3.text

    r4 = client.post(
        "/api/models",
        json={
            "provider_id": pid,
            "model_name": stt_model,
            "billing_mode": "per_minute",
            "billing_config": {"unit_price": 0.60, "round_up_seconds": 0},
        },
    )
    assert r4.status_code == 200, r4.text

    vk = _create_app_key(client, f"mm-billing-app-{ts}", budget_cny=100.0)
    app_key = vk["key_value"]
    app_id = vk["id"]

    # 1) Image flat: 3 images * 0.25 = 0.75 CNY
    resp_img1 = client.post(
        "/v1/images/generations",
        headers={"Authorization": f"Bearer {app_key}"},
        json={"model": img_flat_model, "prompt": "a cyber cat", "n": 3, "size": "1024x1024"},
    )
    assert resp_img1.status_code == 200, resp_img1.text
    assert len(resp_img1.json()["data"]) == 3

    # 2) Image matrix HD: 2 images * 0.55 = 1.10 CNY
    resp_img2 = client.post(
        "/v1/images/generations",
        headers={"Authorization": f"Bearer {app_key}"},
        json={"model": img_matrix_model, "prompt": "hd mountain", "n": 2, "size": "1024x1024", "quality": "hd"},
    )
    assert resp_img2.status_code == 200, resp_img2.text

    # 3) TTS: 500 chars * (2.0 / 10000) = 0.10 CNY
    tts_text = "测" * 500
    resp_tts = client.post(
        "/v1/audio/speech",
        headers={"Authorization": f"Bearer {app_key}"},
        json={"model": tts_model, "input": tts_text, "voice": "alloy", "response_format": "wav"},
    )
    assert resp_tts.status_code == 200, resp_tts.text
    assert resp_tts.content[:4] == b"RIFF"

    # 4) STT: exact 30.0s WAV * (0.60 / 60s) = 0.30 CNY
    wav_30s = _make_wav_bytes(30.0)
    resp_stt = client.post(
        "/v1/audio/transcriptions",
        headers={"Authorization": f"Bearer {app_key}"},
        json={"model": stt_model, "filename": "sample30s.wav", "file_base64": base64.b64encode(wav_30s).decode("ascii")},
    )
    assert resp_stt.status_code == 200, resp_stt.text
    assert abs(resp_stt.json()["duration"] - 30.0) < 0.01

    # Verify total VirtualKey.used_cny = 0.75 + 1.10 + 0.10 + 0.30 = 2.25 CNY!
    keys = client.get("/api/keys").json()
    my_key = next(k for k in keys if k["id"] == app_id)
    assert abs(my_key["used_cny"] - 2.25) < 1e-4, f"Expected 2.25 CNY, got {my_key['used_cny']}"

    # Verify individual AuditLog costs
    logs = client.get("/api/logs?limit=20").json()
    cost_by_model = {row["logical_model"]: row["cost_cny"] for row in logs}
    assert abs(cost_by_model[img_flat_model] - 0.75) < 1e-4
    assert abs(cost_by_model[img_matrix_model] - 1.10) < 1e-4
    assert abs(cost_by_model[tts_model] - 0.10) < 1e-4
    assert abs(cost_by_model[stt_model] - 0.30) < 1e-4


# ==================== 4. REALTIME WEBSOCKET (/v1/realtime) BILLING & 4-TIER FLOW CONTROL ====================


def test_realtime_ws_auth_reject_and_incremental_billing(client: TestClient):
    pid = _get_mock_provider_id(client)
    ts = int(time.time() * 1000)
    rt_model = f"rt-voice-{ts}"

    r_mod = client.post(
        "/api/models",
        json={
            "provider_id": pid,
            "model_name": rt_model,
            "billing_mode": "realtime_ws",
            "billing_config": {
                "price_text_in_per_1m": 100.0,
                "price_text_out_per_1m": 200.0,
                "price_audio_in_per_1m": 1000.0,
                "price_audio_out_per_1m": 2000.0,
                "price_cache_hit_per_1m": 50.0,
                "price_per_minute": 0.0,
            },
        },
    )
    assert r_mod.status_code == 200, r_mod.text

    # 1) Invalid App Key rejected cleanly with 4401 error event
    with client.websocket_connect(f"/v1/realtime?model={rt_model}&api_key=sk-invalid-key") as ws:
        err_msg = ws.receive_json()
        assert err_msg["type"] == "error"
        assert err_msg["error"]["status"] == 401

    # 2) Valid session with exact dual-track token usage verification
    vk = _create_app_key(client, f"rt-app-{ts}", budget_cny=10.0, max_concurrency=1)
    app_key = vk["key_value"]
    app_id = vk["id"]

    with client.websocket_connect(
        f"/v1/realtime?model={rt_model}",
        headers={"Authorization": f"Bearer {app_key}"},
    ) as ws:
        created = ws.receive_json()
        assert created["type"] == "session.created"

        ws.send_json({"type": "session.update", "session": {"voice": "alloy"}})
        updated = ws.receive_json()
        assert updated["type"] == "session.updated"

        ws.send_json({"type": "input_audio_buffer.append", "audio": base64.b64encode(b"\x00\x01" * 1000).decode("ascii")})
        ws.send_json({"type": "input_audio_buffer.commit"})
        committed = ws.receive_json()
        assert committed["type"] == "input_audio_buffer.committed"

        # Inject deterministic mock_usage:
        # text_in: 1000/1M*100 = 0.1, text_out: 500/1M*200 = 0.1,
        # audio_in: 1000/1M*1000 = 1.0, audio_out: 2000/1M*2000 = 4.0 => total = 5.2 CNY
        ws.send_json(
            {
                "type": "response.create",
                "mock_usage": {
                    "input_token_details": {"text_tokens": 1000, "audio_tokens": 1000, "cached_tokens": 0},
                    "output_token_details": {"text_tokens": 500, "audio_tokens": 2000},
                },
            }
        )
        received_types = []
        for _ in range(4):
            ev = ws.receive_json()
            received_types.append(ev["type"])
        assert "response.done" in received_types

    # Verify VirtualKey.used_cny & AuditLog persisted accurately
    keys = client.get("/api/keys").json()
    my_key = next(k for k in keys if k["id"] == app_id)
    assert abs(my_key["used_cny"] - 5.2) < 1e-5, f"Expected 5.2 CNY, got {my_key['used_cny']}"

    # Wait briefly if Starlette TestClient's WS finally-block audit commit is still flushing
    rt_log = None
    for _ in range(20):
        logs = client.get("/api/logs?limit=15").json()
        rt_log = next(
            (row for row in logs if row["logical_model"] == rt_model and row["status_code"] == 200),
            None,
        )
        if rt_log is not None:
            break
        time.sleep(0.05)
    assert rt_log is not None
    assert "realtime_ws" in rt_log["tags"]
    assert rt_log["prompt_tokens"] == 2000
    assert rt_log["completion_tokens"] == 2500
    assert abs(rt_log["cost_cny"] - 5.2) < 1e-5

    # Tier 1 Concurrency Release Check: max_concurrency=1 key can connect again right after close!
    with client.websocket_connect(
        f"/v1/realtime?model={rt_model}",
        subprotocols=["realtime", f"openai-insecure-api-key.{app_key}"],
    ) as ws2:
        created2 = ws2.receive_json()
        assert created2["type"] == "session.created"


def test_realtime_ws_mid_session_budget_cutoff_and_flow_control(client: TestClient):
    pid = _get_mock_provider_id(client)
    ts = int(time.time() * 1000)
    rt_model = f"rt-cutoff-{ts}"

    client.post(
        "/api/models",
        json={
            "provider_id": pid,
            "model_name": rt_model,
            "billing_mode": "realtime_ws",
            "billing_config": {
                "price_text_in_per_1m": 1000.0,
                "price_text_out_per_1m": 1000.0,
                "price_audio_in_per_1m": 10000.0,
                "price_audio_out_per_1m": 10000.0,
                "price_per_minute": 0.0,
            },
        },
    )

    # 1) Mid-session budget cutoff (Tier 4): budget = 0.05 CNY, turn spends 0.10 CNY -> immediate budget_exceeded cutoff!
    vk_low = _create_app_key(client, f"rt-low-budget-{ts}", budget_cny=0.05)
    with client.websocket_connect(
        f"/v1/realtime?model={rt_model}",
        headers={"Authorization": f"Bearer {vk_low['key_value']}"},
    ) as ws:
        assert ws.receive_json()["type"] == "session.created"
        ws.send_json(
            {
                "type": "response.create",
                "mock_usage": {
                    "input_token_details": {"text_tokens": 0, "audio_tokens": 5000, "cached_tokens": 0},
                    "output_token_details": {"text_tokens": 0, "audio_tokens": 5000},
                },
            }
        )
        events = []
        for _ in range(5):
            events.append(ws.receive_json())
        err_ev = next((e for e in events if e.get("type") == "error"), None)
        assert err_ev is not None, f"Expected budget_exceeded error event, got: {events}"
        assert err_ev["error"]["code"] == "budget_exceeded"

    # 2) Frame byte size limit (Tier 2): temporarily lower limit to 2048 bytes and send 4096-byte payload
    vk_fc = _create_app_key(client, f"rt-fc-{ts}", budget_cny=50.0)
    orig_frame_max = settings.omnigate_ws_max_frame_bytes
    orig_mps = settings.omnigate_ws_max_mps
    try:
        settings.omnigate_ws_max_frame_bytes = 2048
        with client.websocket_connect(
            f"/v1/realtime?model={rt_model}",
            headers={"Authorization": f"Bearer {vk_fc['key_value']}"},
        ) as ws:
            assert ws.receive_json()["type"] == "session.created"
            ws.send_json({"type": "session.update", "padding": "X" * 3000})
            ev = ws.receive_json()
            assert ev["type"] == "error"
            assert ev["error"]["code"] == "frame_too_large"

        # 3) Sliding-window MPS rate limit (Tier 2): lower MPS to 2/sec and burst 4 messages
        settings.omnigate_ws_max_frame_bytes = orig_frame_max
        settings.omnigate_ws_max_mps = 2
        with client.websocket_connect(
            f"/v1/realtime?model={rt_model}",
            headers={"Authorization": f"Bearer {vk_fc['key_value']}"},
        ) as ws:
            assert ws.receive_json()["type"] == "session.created"
            saw_rate_limit = False
            for i in range(4):
                ws.send_json({"type": "ping", "seq": i})
                ev = ws.receive_json()
                if ev.get("type") == "error" and ev["error"]["code"] == "rate_limit_exceeded":
                    saw_rate_limit = True
                    break
            assert saw_rate_limit, "Expected rate_limit_exceeded error under MPS burst"
    finally:
        settings.omnigate_ws_max_frame_bytes = orig_frame_max
        settings.omnigate_ws_max_mps = orig_mps
