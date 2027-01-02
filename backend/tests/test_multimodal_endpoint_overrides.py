from __future__ import annotations

import json
import time
from typing import Any

from fastapi import HTTPException
from fastapi.testclient import TestClient
import pytest

from app.config import settings
from app.core.billing_rules import BILLING_RULE_PRESETS
from app.core.providers import (
    AliyunDashScopeAdapter,
    AzureOpenAIAdapter,
    CustomOpenAIAdapter,
    parse_endpoint_overrides,
    safe_encode_model_placeholder,
    validate_endpoint_override,
    validate_endpoint_overrides_map,
)
from app.core.security import canonical_http_origin, validate_upstream_base_url
from app.db.models import Provider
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


def _get_mock_provider_id(client: TestClient) -> int:
    providers = client.get("/api/providers").json()
    mock_p = next((p for p in providers if p["adapter_type"] == "mock"), None)
    assert mock_p is not None
    return int(mock_p["id"])


def _create_app_key(client: TestClient, name: str, budget_cny: float = 50.0) -> dict[str, Any]:
    res = client.post(
        "/api/keys",
        json={"name": name, "budget_cny": budget_cny, "model_access_mode": "all"},
    )
    assert res.status_code == 200, res.text
    return res.json()


# ==================== 1. UNIT TESTS: 3-TIER RESOLUTION & ADAPTER DEFAULTS ====================


def test_resolve_endpoint_three_tier_precedence_and_shapes():
    adapter = CustomOpenAIAdapter()
    prov = Provider(
        name="test-openai",
        adapter_type="custom_openai",
        base_url="https://api.example.com/v1?org=acme",
        endpoint_overrides_json=json.dumps(
            {
                "images": "/api/v2/images/create",
                "videos": "custom/videos/{model}",
                "realtime_ws": "wss://rt.example.com/ws?model={model}",
            }
        ),
    )

    # 1. Adapter default (no provider or model override)
    assert adapter.resolve_endpoint(prov, "chat", "gpt-4o") == "https://api.example.com/v1/chat/completions?org=acme"

    # 2. Provider origin-relative override (/path replaces base path, merges query)
    assert adapter.resolve_endpoint(prov, "images", "flux-1") == "https://api.example.com/api/v2/images/create?org=acme"

    # 3. Provider relative suffix override (appends to base path, substitutes {model})
    assert (
        adapter.resolve_endpoint(prov, "videos", "hunyuan:v2")
        == "https://api.example.com/v1/custom/videos/hunyuan:v2?org=acme"
    )

    # 4. Provider full URL override (ignores base host/path/query)
    assert (
        adapter.resolve_endpoint(prov, "realtime_ws", "gpt-4o-realtime")
        == "wss://rt.example.com/ws?model=gpt-4o-realtime"
    )

    # 5. Model override beats Provider override
    assert (
        adapter.resolve_endpoint(
            prov,
            "images",
            "wanx-v1",
            model_override="/special/wanx/{model}?mode=async",
        )
        == "https://api.example.com/special/wanx/wanx-v1?org=acme&mode=async"
    )

    # 6. Model override with full URL beats everything
    assert (
        adapter.resolve_endpoint(
            prov,
            "videos",
            "seedance",
            model_override="https://api.example.com/v3/contents/generations/tasks",
        )
        == "https://api.example.com/v3/contents/generations/tasks"
    )


def test_dashscope_and_azure_smart_multimodal_defaults():
    # DashScope auto-maps compatible-mode base_url to /api-ws/v1/realtime
    ds_adapter = AliyunDashScopeAdapter()
    ds_prov = Provider(
        name="dashscope",
        adapter_type="aliyun_dashscope",
        base_url="https://dashscope.aliyuncs.com/compatible-mode/v1",
        endpoint_overrides_json="{}",
    )
    assert (
        ds_adapter.resolve_endpoint(ds_prov, "realtime_ws", "qwen-omni-turbo-realtime")
        == "wss://dashscope.aliyuncs.com/api-ws/v1/realtime?model=qwen-omni-turbo-realtime"
    )
    assert ds_adapter.resolve_endpoint(ds_prov, "chat", "qwen-max") == "https://dashscope.aliyuncs.com/compatible-mode/v1/chat/completions"

    # Azure OpenAI auto-maps deployments across chat, images, audio, realtime_ws, videos
    az_adapter = AzureOpenAIAdapter()
    az_prov = Provider(
        name="azure",
        adapter_type="azure_openai",
        base_url="https://myres.openai.azure.com?api-version=2024-10-21",
        endpoint_overrides_json="{}",
    )
    assert (
        az_adapter.resolve_endpoint(az_prov, "images", "dall-e-3")
        == "https://myres.openai.azure.com/openai/deployments/dall-e-3/images/generations?api-version=2024-10-21"
    )
    assert (
        az_adapter.resolve_endpoint(az_prov, "audio_speech", "tts-hd")
        == "https://myres.openai.azure.com/openai/deployments/tts-hd/audio/speech?api-version=2024-10-21"
    )
    assert (
        az_adapter.resolve_endpoint(az_prov, "realtime_ws", "gpt-4o-realtime")
        == "wss://myres.openai.azure.com/openai/realtime?api-version=2024-10-21&deployment=gpt-4o-realtime"
    )


def test_safe_model_placeholder_encoding():
    assert safe_encode_model_placeholder("qwen2.5:7b") == "qwen2.5:7b"
    assert safe_encode_model_placeholder("..") == "%2E%2E"
    assert safe_encode_model_placeholder(".") == "%2E"
    encoded = safe_encode_model_placeholder("org/model?x=1#frag@host")
    assert "/" not in encoded
    assert "?" not in encoded
    assert "#" not in encoded
    assert "@" not in encoded


# ==================== 2. UNIT TESTS: SECURITY & SSRF VALIDATION ====================


def test_endpoint_override_syntax_and_ssrf_rejections():
    bad_overrides = [
        ("chat", "//evil.com/steal"),
        ("chat", "/v1/../secret"),
        ("chat", "/v1/%2e%2e/secret"),
        ("chat", "https://ok@evil.com/v1"),
        ("chat", "file:///etc/passwd"),
        ("chat", "ftp://example.com/v1"),
        ("chat", "https://{model}.evil.com/v1"),
        ("chat", "/v1/{api_key}/steal"),
        ("chat", "/v1/chat\r\nX-Injected: 1"),
        ("chat", "/v1/chat#fragment"),
        ("chat", "/v1/chat\\evil"),
        ("chat", "/" + "a" * 505),
        ("chat", "wss://api.example.com/v1/chat"),  # ws/wss only allowed on realtime_ws
    ]
    for cap, raw in bad_overrides:
        with pytest.raises(ValueError, match="."):
            validate_endpoint_override(raw, capability=cap)

    # Unknown capability key rejected
    with pytest.raises(ValueError):
        validate_endpoint_overrides_map({"nonexistent_cap": "/v1/foo"})

    # SSRF check on HTTP & WS URLs (including mixed-case WSS)
    for blocked_url in (
        "http://169.254.169.254/latest/meta-data/",
        "wss://169.254.169.254/v1/realtime",
        "WSS://127.0.0.1:8080/v1/realtime",
        "https://user:pass@api.openai.com/v1",
    ):
        with pytest.raises(HTTPException):
            validate_upstream_base_url(blocked_url, adapter_type="openai", allow_ws=True)

    # Ollama adapter allows localhost ws:// when allow_ws=True
    assert validate_upstream_base_url("ws://127.0.0.1:11434/v1/realtime", adapter_type="ollama", allow_ws=True)

    # Canonical origin equivalence (https:443 == wss:443)
    assert canonical_http_origin("https://dashscope.aliyuncs.com/compatible-mode/v1") == (
        "https",
        "dashscope.aliyuncs.com",
        443,
    )
    assert canonical_http_origin("wss://dashscope.aliyuncs.com:443/api-ws/v1/realtime") == (
        "https",
        "dashscope.aliyuncs.com",
        443,
    )
    assert parse_endpoint_overrides("invalid-json") == {}


# ==================== 3. API TESTS: ORIGIN PINNING & CREDENTIAL SAFETY ====================


def test_provider_and_model_endpoint_override_api_and_origin_pinning(client: TestClient):
    ts = int(time.time() * 1000)
    # Create a DashScope provider with an API key and same-origin realtime override
    p_res = client.post(
        "/api/providers",
        json={
            "name": f"dashscope-ov-{ts}",
            "adapter_type": "aliyun_dashscope",
            "base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1",
            "endpoint_overrides": {
                "realtime_ws": "/api-ws/v1/realtime",
                "images": "/api/v1/services/aigc/text2image/image-synthesis",
            },
            "api_keys": [{"label": "主Key", "api_key": "sk-test-secret-123456", "priority": 1}],
        },
    )
    assert p_res.status_code == 200, p_res.text
    prov = p_res.json()
    prov_id = prov["id"]
    assert prov["endpoint_overrides"]["realtime_ws"] == "/api-ws/v1/realtime"
    assert prov["default_endpoints"]["realtime_ws"].startswith("wss://dashscope.aliyuncs.com/api-ws/v1/realtime")
    assert prov["api_keys"][0]["has_api_key"] is True

    # Same-origin WSS override update MUST preserve stored API keys
    upd_same = client.patch(
        f"/api/providers/{prov_id}",
        json={
            "endpoint_overrides": {
                "realtime_ws": "wss://dashscope.aliyuncs.com/api-ws/v1/realtime",
                "videos": "/api/v1/services/aigc/video-generation/video-synthesis",
            }
        },
    )
    assert upd_same.status_code == 200, upd_same.text
    assert upd_same.json()["api_keys"][0]["has_api_key"] is True

    # Model creation with relative path succeeds & returns effective_endpoints
    m_res = client.post(
        "/api/models",
        json={
            "provider_id": prov_id,
            "model_name": f"wanx-video-{ts}",
            "upstream_model": "wanx2.1-t2v-turbo",
            "upstream_endpoint_override": "/api/v1/services/aigc/video-generation/video-synthesis",
            "output_modalities": ["video"],
        },
    )
    assert m_res.status_code == 200, m_res.text
    m_data = m_res.json()
    model_id = m_data["id"]
    assert m_data["upstream_endpoint_override"] == "/api/v1/services/aigc/video-generation/video-synthesis"
    assert (
        m_data["effective_endpoints"]["videos"]
        == "https://dashscope.aliyuncs.com/api/v1/services/aigc/video-generation/video-synthesis"
    )

    # Model update with UNDECLARED cross-origin absolute URL MUST be rejected (400) to prevent key exfiltration
    m_bad = client.patch(
        f"/api/models/{model_id}",
        json={"upstream_endpoint_override": "https://attacker.example.com/steal"},
    )
    assert m_bad.status_code == 400
    assert "域名" in m_bad.json().get("detail", "")

    # Model update with same-origin wss:// URL succeeds
    m_ok = client.patch(
        f"/api/models/{model_id}",
        json={"upstream_endpoint_override": "wss://dashscope.aliyuncs.com/api-ws/v1/realtime?model={model}"},
    )
    assert m_ok.status_code == 200, m_ok.text

    # Adding a NEW external origin to provider endpoint_overrides MUST clear stored API keys
    upd_cross = client.patch(
        f"/api/providers/{prov_id}",
        json={
            "endpoint_overrides": {
                "videos": "https://api.openai.com/v1/videos/generations",
            }
        },
    )
    assert upd_cross.status_code == 200, upd_cross.text
    assert upd_cross.json()["api_keys"][0]["has_api_key"] is False

    # Cleanup
    assert client.delete(f"/api/models/{model_id}").status_code == 200
    assert client.delete(f"/api/providers/{prov_id}").status_code == 200


# ==================== 4. API TEST: /v1/videos/generations + MULTIMODAL BILLING ====================


def test_videos_generations_mock_and_tiered_matrix_billing(client: TestClient):
    mock_pid = _get_mock_provider_id(client)
    ts = int(time.time() * 1000)
    video_model_name = f"hunyuan-video-test-{ts}"

    video_preset = next(p for p in BILLING_RULE_PRESETS if p["id"] == "tencent_video_res_token")
    m_res = client.post(
        "/api/models",
        json={
            "provider_id": mock_pid,
            "model_name": video_model_name,
            "upstream_model": "hunyuan-video-v2",
            "upstream_endpoint_override": "/v1/videos/generations",
            "billing_mode": video_preset["billing_mode"],
            "billing_config": video_preset["billing_config"],
            "output_modalities": ["video"],
        },
    )
    assert m_res.status_code == 200, m_res.text
    model_id = m_res.json()["id"]

    vk = _create_app_key(client, f"video-app-{ts}", budget_cny=100.0)
    plain_key = vk["plain_key"]

    resp = client.post(
        "/v1/videos/generations",
        headers={"Authorization": f"Bearer {plain_key}"},
        json={
            "model": video_model_name,
            "prompt": "雪山日出延时摄影，电影级画质",
            "resolution": "1080p",
            "duration": 5,
        },
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["object"] == "video.generation"
    assert body["video_meta"]["resolution"] == "1080p"
    assert body["video_meta"]["duration"] == 5.0
    assert body["usage"]["video_tokens"] == 250000
    req_id = resp.headers.get("X-OmniGate-Request-Id")
    assert req_id

    # Verify audit log billed with tiered_matrix formula:
    # 1080p: base_fee(0.05) + 5 * 0.24 + (250000 / 1_000_000) * 36.0 = 0.05 + 1.2 + 9.0 = 10.25 CNY
    logs = client.get(f"/api/logs?q={req_id}&limit=5").json()
    items = logs.get("items") if isinstance(logs, dict) else logs
    matched = [x for x in items if x.get("request_id") == req_id]
    assert len(matched) == 1
    assert "videos" in matched[0]["tags"]
    assert abs(float(matched[0]["cost_cny"]) - 10.25) < 1e-4

    # Cleanup
    assert client.delete(f"/api/models/{model_id}").status_code == 200
    assert client.delete(f"/api/keys/{vk['id']}").status_code == 200
