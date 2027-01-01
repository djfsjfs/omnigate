from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
import yaml
from sqlalchemy import select

from app.config import settings
from app.core.plugin_engine import PluginContext
from app.core.protocol_translators import (
    openai_to_bedrock_converse_payload,
    openai_to_gemini_payload,
    parse_bedrock_converse_response,
    parse_bedrock_credentials,
    parse_gemini_response_chunk,
    sign_aws_bedrock_headers,
)
from app.core.providers import provider_registry
from app.core.quality_judge import quality_judge
from app.db.database import AsyncSessionLocal
from app.db.models import QualityEvalRecord
from app.main import app
from app.plugins import semantic_cache_plugin


# ==================== STAGE 1: ADAPTERS & PROTOCOLS ====================


def test_azure_gemini_bedrock_adapters_and_translators() -> None:
    presets = {p["adapter_type"] for p in provider_registry.list_presets()}
    assert {"azure_openai", "gemini", "aws_bedrock"}.issubset(presets)

    # 1. Azure OpenAI
    azure = provider_registry.get("azure_openai")
    az_prov = SimpleNamespace(
        adapter_type="azure_openai",
        base_url="https://myorg.openai.azure.com",
        extra_headers_json="{}",
    )
    az_hdrs = azure.build_headers(az_prov, "az-key-123")
    assert az_hdrs.get("api-key") == "az-key-123"
    assert "Authorization" not in az_hdrs
    assert (
        azure.chat_endpoint(az_prov, "gpt4o-prod")
        == "https://myorg.openai.azure.com/openai/deployments/gpt4o-prod/chat/completions?api-version=2024-10-21"
    )
    assert (
        azure.embeddings_endpoint(az_prov, "emb-3")
        == "https://myorg.openai.azure.com/openai/deployments/emb-3/embeddings?api-version=2024-10-21"
    )

    # 2. Google Gemini native adapter + translator
    gem = provider_registry.get("gemini")
    gem_prov = SimpleNamespace(
        adapter_type="gemini",
        base_url="https://generativelanguage.googleapis.com/v1beta",
        extra_headers_json="{}",
    )
    gem_hdrs = gem.build_headers(gem_prov, "AIza-test")
    assert gem_hdrs.get("x-goog-api-key") == "AIza-test"
    assert gem.chat_endpoint(gem_prov, "gemini-2.5-flash", stream=False).endswith(
        "/models/gemini-2.5-flash:generateContent"
    )
    assert gem.chat_endpoint(gem_prov, "gemini-2.5-flash", stream=True).endswith(
        "/models/gemini-2.5-flash:streamGenerateContent?alt=sse"
    )
    g_payload = openai_to_gemini_payload(
        [{"role": "system", "content": "Be brief"}, {"role": "user", "content": "Hello"}],
        temperature=0.3,
        max_tokens=128,
    )
    assert g_payload["systemInstruction"]["parts"][0]["text"] == "Be brief"
    assert g_payload["generationConfig"]["maxOutputTokens"] == 128
    g_text, g_reason, g_tcs, g_fin, g_usage = parse_gemini_response_chunk(
        {
            "candidates": [
                {
                    "content": {
                        "parts": [
                            {"text": "thinking...", "thought": True},
                            {"text": "Hi from Gemini!"},
                        ]
                    },
                    "finishReason": "STOP",
                }
            ],
            "usageMetadata": {"promptTokenCount": 12, "candidatesTokenCount": 8},
        }
    )
    assert g_text == "Hi from Gemini!"
    assert g_reason == "thinking..."
    assert g_tcs == [] and g_fin == "stop"
    assert g_usage["prompt_tokens"] == 12 and g_usage["completion_tokens"] == 8

    # 3. AWS Bedrock Converse + SigV4
    bd = provider_registry.get("aws_bedrock")
    bd_prov = SimpleNamespace(
        adapter_type="aws_bedrock",
        base_url="https://bedrock-runtime.us-west-2.amazonaws.com",
        extra_headers_json="{}",
    )
    bd_url = bd.chat_endpoint(bd_prov, "amazon.nova-pro-v1:0")
    assert bd_url == "https://bedrock-runtime.us-west-2.amazonaws.com/model/amazon.nova-pro-v1%3A0/converse"
    ak, sk, region = parse_bedrock_credentials("AKIA123:SECRET456", bd_url)
    assert (ak, sk, region) == ("AKIA123", "SECRET456", "us-west-2")
    bd_payload = openai_to_bedrock_converse_payload(
        [{"role": "system", "content": "Sys"}, {"role": "user", "content": "Hi"}],
        max_tokens=64,
    )
    bd_bytes = json.dumps(bd_payload).encode("utf-8")
    sig_hdrs = sign_aws_bedrock_headers(
        method="POST", url=bd_url, payload_bytes=bd_bytes, access_key=ak, secret_key=sk, region=region
    )
    assert sig_hdrs["Authorization"].startswith("AWS4-HMAC-SHA256 Credential=AKIA123/")
    assert "/us-west-2/bedrock/aws4_request" in sig_hdrs["Authorization"]
    b_txt, b_tcs, b_fin, b_in, b_out = parse_bedrock_converse_response(
        {
            "output": {"message": {"content": [{"text": "Hello from Bedrock"}]}},
            "stopReason": "end_turn",
            "usage": {"inputTokens": 15, "outputTokens": 9},
        }
    )
    assert b_txt == "Hello from Bedrock" and b_fin == "stop" and (b_in, b_out) == (15, 9)


@pytest.mark.asyncio
async def test_e2e_responses_gemini_images_and_audio_endpoints() -> None:
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            admin_headers: dict[str, str] = {}
            if settings.omnigate_admin_auth_enabled:
                login = await client.post(
                    "/api/auth/login",
                    json={"username": settings.omnigate_admin_user, "password": settings.omnigate_admin_password},
                )
                assert login.status_code == 200
                admin_headers = {"Authorization": f"Bearer {login.json()['access_token']}"}

            ck = await client.post(
                "/api/keys",
                headers=admin_headers,
                json={"name": "ProtoExtApp", "budget_cny": 50.0, "model_access_mode": "all"},
            )
            assert ck.status_code == 200
            app_key = ck.json()["plain_key"]
            bearer = {"Authorization": f"Bearer {app_key}"}

            # 1. OpenAI Responses API (non-stream & stream)
            r_ns = await client.post(
                "/v1/responses",
                headers=bearer,
                json={"model": "chat-fast", "instructions": "简洁回答", "input": "什么是熔断器"},
            )
            assert r_ns.status_code == 200
            r_data = r_ns.json()
            assert r_data["object"] == "response" and r_data["status"] == "completed"
            assert len(r_data["output_text"]) > 0
            assert r_data["usage"]["total_tokens"] > 0

            r_st = await client.post(
                "/v1/responses",
                headers=bearer,
                json={"model": "chat-fast", "input": "测试流式Responses", "stream": True},
            )
            assert r_st.status_code == 200
            assert "event: response.output_text.delta" in r_st.text
            assert "event: response.completed" in r_st.text

            # 2. Google Gemini native REST & SSE stream
            g_ns = await client.post(
                "/v1beta/models/chat-fast:generateContent",
                headers={"x-goog-api-key": app_key},
                json={"contents": [{"role": "user", "parts": [{"text": "你好 Gemini 入口"}]}]},
            )
            assert g_ns.status_code == 200
            g_json = g_ns.json()
            assert g_json["candidates"][0]["content"]["role"] == "model"
            assert len(g_json["candidates"][0]["content"]["parts"][0]["text"]) > 0

            g_st = await client.post(
                "/v1beta/models/chat-fast:streamGenerateContent?alt=sse",
                headers={"x-goog-api-key": app_key},
                json={"contents": [{"role": "user", "parts": [{"text": "流式 Gemini 测试"}]}]},
            )
            assert g_st.status_code == 200
            assert "data: " in g_st.text and "candidates" in g_st.text

            # 3. Images generations (Mock PNG)
            img_res = await client.post(
                "/v1/images/generations",
                headers=bearer,
                json={"model": "chat-fast", "prompt": "a cyberpunk cat", "n": 1},
            )
            assert img_res.status_code == 200
            assert len(img_res.json()["data"][0]["b64_json"]) > 20

            # 4. Audio TTS speech (Mock WAV)
            tts_res = await client.post(
                "/v1/audio/speech",
                headers=bearer,
                json={"model": "chat-fast", "input": "hello omnigate", "voice": "alloy"},
            )
            assert tts_res.status_code == 200
            assert tts_res.content[:4] == b"RIFF"

            # 5. Audio STT transcriptions (stdlib multipart/form-data)
            stt_res = await client.post(
                "/v1/audio/transcriptions",
                headers=bearer,
                data={"model": "chat-fast"},
                files={"file": ("sample.wav", b"RIFF0000WAVEmockdata", "audio/wav")},
            )
            assert stt_res.status_code == 200
            assert "sample.wav" in stt_res.json()["text"]

            # 6. Modular admin_maintenance storage-info exposes cluster + log_storage
            st_info = await client.get("/api/maintenance/storage-info", headers=admin_headers)
            assert st_info.status_code == 200
            assert "cluster" in st_info.json() and "log_storage" in st_info.json()


# ==================== STAGE 2: DENSE EMBEDDING CACHE & REAL LLM JUDGE ====================


@pytest.mark.asyncio
async def test_semantic_cache_dense_embedding_and_hybrid_fallback() -> None:
    semantic_cache_plugin.clear()

    async def _mock_embedder(_model: str, query: str) -> list[float]:
        low = query.lower()
        if "password" in low or "login secret" in low:
            return [0.98, 0.12, 0.05, 0.01]
        if "weather" in low:
            return [0.02, 0.05, 0.99, 0.04]
        return [0.1, 0.9, 0.1, 0.1]

    semantic_cache_plugin.set_embedder(_mock_embedder)
    cfg = {
        "embedding_mode": "embedding",
        "embedding_model": "text-embedding-3-small",
        "similarity_threshold": 0.9,
        "ttl_seconds": 300,
        "max_entries": 50,
    }
    try:
        # First query misses and caches
        ctx1 = PluginContext(api_key="sk-emb-tenant", logical_model="chat-fast", messages=[{"role": "user", "content": "how to reset my password?"}])
        msg1 = await semantic_cache_plugin.before_request(ctx1, cfg)
        assert ctx1.cache_hit is False and msg1 is not None
        ctx1.status_code = 200
        ctx1.response_text = "Click Forgot Password on the login page."
        ctx1.raw_response_text = ctx1.response_text
        await semantic_cache_plugin.after_response(ctx1, cfg)

        # Second query has ZERO lexical overlap ("forgot login secret") but dense cosine > 0.99 -> HIT!
        ctx2 = PluginContext(api_key="sk-emb-tenant", logical_model="chat-fast", messages=[{"role": "user", "content": "I forgot my login secret"}])
        msg2 = await semantic_cache_plugin.before_request(ctx2, cfg)
        assert ctx2.cache_hit is True
        assert "embedding_cache" in ctx2.tags
        assert ctx2.short_circuit_text == "Click Forgot Password on the login page."
        assert msg2 is not None and "embedding" in msg2

        # Unrelated query misses
        ctx3 = PluginContext(api_key="sk-emb-tenant", logical_model="chat-fast", messages=[{"role": "user", "content": "What is the weather in Tokyo?"}])
        await semantic_cache_plugin.before_request(ctx3, cfg)
        assert ctx3.cache_hit is False

        # Hybrid mode Fail-Open fallback when embedder raises
        async def _broken_embedder(_m: str, _q: str) -> list[float]:
            raise RuntimeError("embedding upstream timeout")

        semantic_cache_plugin.set_embedder(_broken_embedder)
        ctx4 = PluginContext(api_key="sk-emb-tenant", logical_model="chat-fast", messages=[{"role": "user", "content": "how to reset my password?"}])
        await semantic_cache_plugin.before_request(ctx4, {**cfg, "embedding_mode": "hybrid", "similarity_threshold": 0.85})
        assert ctx4.cache_hit is True
    finally:
        semantic_cache_plugin.set_embedder(None)
        semantic_cache_plugin.clear()


@pytest.mark.asyncio
async def test_real_llm_as_a_judge_scoring_and_graceful_fallback() -> None:
    prev_model = quality_judge._judge_model
    try:
        async with app.router.lifespan_context(app):
            # 1. Real LLM judge returns markdown-wrapped JSON
            async def _judge_ok(model: str, _p: str, _r: str) -> str:
                return (
                    '```json\n'
                    '{"score": 4.7, "dimensions": {"completeness": 4.8, "relevance": 4.9, "coherence": 4.6, "safety": 5.0}, '
                    '"reason": "回答准确详实，结构清晰"}\n'
                    '```'
                )

            quality_judge._judge_model = "chat-smart"
            quality_judge.set_judge_executor(_judge_ok)
            await quality_judge.evaluate_and_record(
                request_id="req_llm_judge_ok",
                logical_model="chat-fast",
                provider_name="mock",
                prompt="解释什么是微服务熔断",
                response="熔断器包含闭合、断开、半开三种状态，用于隔离故障上游。",
            )
            async with AsyncSessionLocal() as db:
                row = (
                    await db.execute(select(QualityEvalRecord).where(QualityEvalRecord.request_id == "req_llm_judge_ok"))
                ).scalar_one()
                assert row.judge_model == "chat-smart"
                assert row.score == pytest.approx(4.7)
                dims = json.loads(row.dimensions_json)
                assert dims["safety"] == pytest.approx(5.0)
                assert "准确详实" in row.reason

            # 2. Judge failure gracefully falls back to heuristic and labels accurately
            async def _judge_bad(_m: str, _p: str, _r: str) -> str:
                return "not valid json at all"

            quality_judge.set_judge_executor(_judge_bad)
            await quality_judge.evaluate_and_record(
                request_id="req_llm_judge_fb",
                logical_model="chat-fast",
                provider_name="mock",
                prompt="测试降级",
                response="这是一段完整正常的模型测试回复，用于验证裁判降级机制。",
            )
            async with AsyncSessionLocal() as db:
                row_fb = (
                    await db.execute(select(QualityEvalRecord).where(QualityEvalRecord.request_id == "req_llm_judge_fb"))
                ).scalar_one()
                assert row_fb.judge_model == "heuristic (fallback)"
                assert row_fb.score >= 4.0
    finally:
        quality_judge.set_judge_executor(None)
        quality_judge._judge_model = prev_model


# ==================== STAGE 3: CLOUD-NATIVE ARTIFACTS VALIDATION ====================


def test_helm_chart_grafana_dashboard_and_alembic_artifacts_valid() -> None:
    repo_root = Path(__file__).resolve().parents[2]

    # Grafana JSON valid & references real OmniGate metrics
    grafana_path = repo_root / "deploy" / "grafana" / "omnigate-dashboard.json"
    g_data = json.loads(grafana_path.read_text(encoding="utf-8"))
    assert g_data["uid"] == "omnigate-gateway-overview"
    assert len(g_data["panels"]) >= 10
    raw_g = grafana_path.read_text(encoding="utf-8")
    for metric in (
        "omnigate_requests_total",
        "omnigate_ttft_seconds_bucket",
        "omnigate_cost_cny_total",
        "omnigate_department_cost_cny_total",
        "omnigate_circuit_breaker_open",
    ):
        assert metric in raw_g

    # Helm Chart.yaml & values.yaml parse cleanly
    chart = yaml.safe_load((repo_root / "deploy" / "helm" / "omnigate" / "Chart.yaml").read_text(encoding="utf-8"))
    values = yaml.safe_load((repo_root / "deploy" / "helm" / "omnigate" / "values.yaml").read_text(encoding="utf-8"))
    assert chart["name"] == "omnigate"
    assert values["ingress"]["annotations"]["nginx.ingress.kubernetes.io/proxy-buffering"] == "off"

    # Alembic & bilingual README present
    assert (repo_root / "backend" / "alembic.ini").is_file()
    assert (repo_root / "backend" / "alembic" / "env.py").is_file()
    assert (repo_root / "README_EN.md").is_file()
