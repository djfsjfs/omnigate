from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import httpx

from app.core.http_client import get_http_client
from app.core.security import decrypt_secret, validate_upstream_base_url_async
from app.db.models import Provider, ProviderApiKey

_BLOCKED_TRANSPORT_HEADERS = {
    "host",
    "content-length",
    "transfer-encoding",
    "connection",
    "keep-alive",
    "proxy-connection",
    "te",
    "trailer",
    "upgrade",
}


def breaker_key_for_api_key(provider_name: str, key_label: str) -> str:
    return f"{provider_name}::{key_label}"


@dataclass
class ProviderPreset:
    adapter_type: str
    label: str
    default_base_url: str
    requires_api_key: bool
    suggested_models: list[str]
    default_price_in: float
    default_price_out: float
    description: str
    default_headers: dict[str, str] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "adapter_type": self.adapter_type,
            "label": self.label,
            "default_base_url": self.default_base_url,
            "requires_api_key": self.requires_api_key,
            "suggested_models": self.suggested_models,
            "default_price_in": self.default_price_in,
            "default_price_out": self.default_price_out,
            "description": self.description,
            "default_headers": self.default_headers,
        }


class BaseProviderAdapter:
    """可扩展的供应商协议适配器"""

    preset: ProviderPreset

    def build_headers(self, provider: Provider, api_key_str: str) -> dict[str, str]:
        headers: dict[str, str] = {"Content-Type": "application/json"}

        def _set_header_ci(name: str, val: str) -> None:
            clean_name = name.replace("\r", "").replace("\n", "").strip()
            clean_val = val.replace("\r", "").replace("\n", "").strip()
            if not clean_name:
                return
            nl = clean_name.lower()
            if nl in _BLOCKED_TRANSPORT_HEADERS:
                return
            for existing in list(headers.keys()):
                if existing.lower() == nl:
                    del headers[existing]
            headers[clean_name] = clean_val

        for dk, dv in (self.preset.default_headers or {}).items():
            if dk and dv is not None:
                _set_header_ci(str(dk), str(dv))
        if api_key_str and api_key_str.strip():
            _set_header_ci("Authorization", f"Bearer {api_key_str.strip()}")
        try:
            extra = json.loads(provider.extra_headers_json or "{}")
            if isinstance(extra, dict):
                for k, v in extra.items():
                    if k and v is not None:
                        _set_header_ci(str(k), str(v))
        except json.JSONDecodeError:
            pass
        return headers

    @staticmethod
    def normalize_base_url(raw_url: str) -> str:
        raw = (raw_url or "").strip()
        if not raw:
            return ""
        parts = urlsplit(raw)
        path = (parts.path or "").rstrip("/")
        for suffix in ("/chat/completions", "/embeddings", "/models"):
            if path.lower().endswith(suffix):
                path = path[: -len(suffix)].rstrip("/")
        return urlunsplit((parts.scheme, parts.netloc, path, parts.query, parts.fragment)).rstrip("/")

    def _append_endpoint(self, base_url: str, endpoint: str) -> str:
        base = self.normalize_base_url(base_url or self.preset.default_base_url)
        parts = urlsplit(base)
        new_path = (parts.path or "").rstrip("/") + endpoint
        return urlunsplit((parts.scheme, parts.netloc, new_path, parts.query, parts.fragment))

    def chat_endpoint(self, provider: Provider, upstream_model: str = "", *, stream: bool = False) -> str:
        return self._append_endpoint(provider.base_url, "/chat/completions")

    def models_endpoint(self, provider: Provider) -> str:
        return self._append_endpoint(provider.base_url, "/models")

    def embeddings_endpoint(self, provider: Provider, upstream_model: str = "") -> str:
        return self._append_endpoint(provider.base_url, "/embeddings")

    def images_endpoint(self, provider: Provider) -> str:
        return self._append_endpoint(provider.base_url, "/images/generations")

    def audio_speech_endpoint(self, provider: Provider) -> str:
        return self._append_endpoint(provider.base_url, "/audio/speech")

    def audio_transcriptions_endpoint(self, provider: Provider) -> str:
        return self._append_endpoint(provider.base_url, "/audio/transcriptions")

    def realtime_ws_endpoint(self, provider: Provider, upstream_model: str = "") -> str:
        from urllib.parse import quote

        http_url = self._append_endpoint(provider.base_url, "/realtime")
        parts = urlsplit(http_url)
        ws_scheme = "wss" if parts.scheme == "https" else "ws"
        q = parts.query
        if upstream_model:
            model_q = f"model={quote(upstream_model, safe='')}"
            q = f"{q}&{model_q}" if q else model_q
        return urlunsplit((ws_scheme, parts.netloc, parts.path, q, ""))

    def is_mock_mode(self, provider: Provider) -> bool:
        return provider.adapter_type == "mock"

    def is_key_ready(self, provider: Provider, key: ProviderApiKey | None) -> bool:
        if provider.adapter_type == "mock":
            return True
        if not self.preset.requires_api_key:
            return True
        return bool(key and key.enabled and decrypt_secret(key.api_key).strip())

    async def probe_and_fetch_models(
        self,
        provider: Provider,
        key: ProviderApiKey | None = None,
    ) -> tuple[bool, str, list[str]]:
        if provider.adapter_type == "mock":
            existing = [m.upstream_model for m in (provider.models or [])]
            return True, "内置 Mock 演示供应商连通正常", existing or list(self.preset.suggested_models)

        if not provider.base_url.strip():
            return False, "未配置 Base URL", []

        try:
            await validate_upstream_base_url_async(provider.base_url, provider.adapter_type)
        except Exception as exc:
            detail = getattr(exc, "detail", str(exc))
            return False, str(detail), list(self.preset.suggested_models)

        use_key = key
        if use_key is None and provider.api_keys:
            use_key = next((k for k in provider.api_keys if k.enabled and decrypt_secret(k.api_key).strip()), None)

        api_key_str = decrypt_secret(use_key.api_key).strip() if (use_key and (key is not None or use_key.enabled)) else ""
        if self.preset.requires_api_key and not api_key_str:
            return False, "该供应商尚未填写任何有效 API Key，请先添加 Key 后再测试", list(self.preset.suggested_models)

        headers = self.build_headers(provider, api_key_str)
        try:
            client = get_http_client()
            resp = await client.get(self.models_endpoint(provider), headers=headers, timeout=httpx.Timeout(10.0))
            if resp.status_code >= 400:
                return (
                    False,
                    f"HTTP {resp.status_code}: {resp.text[:180]}",
                    list(self.preset.suggested_models),
                )
            try:
                data = resp.json()
            except ValueError:
                return (
                    False,
                    f"上游返回非 JSON 响应（HTTP {resp.status_code}）: {resp.text[:140]}",
                    list(self.preset.suggested_models),
                )
            if isinstance(data, list):
                raw_list = data
            elif isinstance(data, dict):
                raw_list = data.get("data") or data.get("models") or []
            else:
                raw_list = []
            discovered: list[str] = []
            seen_ids: set[str] = set()
            for item in raw_list:
                mid = ""
                if isinstance(item, dict) and item.get("id"):
                    mid = str(item["id"]).strip()
                elif isinstance(item, dict) and item.get("name"):
                    mid = str(item["name"]).strip()
                if mid and mid not in seen_ids:
                    seen_ids.add(mid)
                    discovered.append(mid)
            key_hint = f"（使用 Key: {use_key.label}）" if use_key else ""
            if not discovered:
                fallback_models = list(self.preset.suggested_models)
                return True, f"连通成功{key_hint}，但上游未返回模型目录（展示预设参考模型）", fallback_models[:50]
            return True, f"连通成功{key_hint}，拉取到 {len(discovered)} 个模型", discovered[:50]
        except Exception as exc:
            return False, f"连接失败: {exc}", list(self.preset.suggested_models)


class DeepSeekAdapter(BaseProviderAdapter):
    preset = ProviderPreset(
        adapter_type="deepseek",
        label="DeepSeek 官方",
        default_base_url="https://api.deepseek.com/v1",
        requires_api_key=True,
        suggested_models=["deepseek-chat", "deepseek-reasoner"],
        default_price_in=2.0,
        default_price_out=8.0,
        description="DeepSeek 官方接口（支持多 API Key 池及模型独立绑定）",
    )


class AliyunDashScopeAdapter(BaseProviderAdapter):
    preset = ProviderPreset(
        adapter_type="aliyun_dashscope",
        label="阿里云百炼 (DashScope)",
        default_base_url="https://dashscope.aliyuncs.com/compatible-mode/v1",
        requires_api_key=True,
        suggested_models=["qwen-max", "qwen-plus", "qwen-turbo", "qwen-long"],
        default_price_in=2.0,
        default_price_out=6.0,
        description="阿里云百炼 OpenAI 兼容接口（可按模型绑定不同业务 Key 或走 Key 池）",
    )


class ZhipuAdapter(BaseProviderAdapter):
    preset = ProviderPreset(
        adapter_type="zhipu",
        label="智谱 BigModel",
        default_base_url="https://open.bigmodel.cn/api/paas/v4",
        requires_api_key=True,
        suggested_models=["glm-4-plus", "glm-4-air", "glm-4-flash"],
        default_price_in=0.5,
        default_price_out=0.5,
        description="智谱开放平台（GLM-4 系列）",
    )


class MoonshotAdapter(BaseProviderAdapter):
    preset = ProviderPreset(
        adapter_type="moonshot",
        label="月之暗面 Kimi",
        default_base_url="https://api.moonshot.cn/v1",
        requires_api_key=True,
        suggested_models=["moonshot-v1-8k", "moonshot-v1-32k", "moonshot-v1-128k"],
        default_price_in=12.0,
        default_price_out=12.0,
        description="Moonshot Kimi 长上下文模型",
    )


class VolcengineAdapter(BaseProviderAdapter):
    preset = ProviderPreset(
        adapter_type="volcengine",
        label="火山引擎 豆包 (Ark)",
        default_base_url="https://ark.cn-beijing.volces.com/api/v3",
        requires_api_key=True,
        suggested_models=["doubao-1-5-pro-32k-250115", "doubao-1-5-lite-32k-250115"],
        default_price_in=0.8,
        default_price_out=2.0,
        description="火山方舟 OpenAI 兼容接口（支持模型 ID 或接入点 ep-xxx）",
    )


class OllamaAdapter(BaseProviderAdapter):
    preset = ProviderPreset(
        adapter_type="ollama",
        label="本地 Ollama",
        default_base_url="http://127.0.0.1:11434/v1",
        requires_api_key=False,
        suggested_models=["qwen2.5:7b", "deepseek-r1:7b", "llama3.1:8b"],
        default_price_in=0.0,
        default_price_out=0.0,
        description="本机或内网 Ollama 服务，免 API Key",
    )


class CustomOpenAIAdapter(BaseProviderAdapter):
    preset = ProviderPreset(
        adapter_type="custom_openai",
        label="自定义供应商 (OpenAI 兼容)",
        default_base_url="https://your-api.example.com/v1",
        requires_api_key=True,
        suggested_models=[],
        default_price_in=1.0,
        default_price_out=4.0,
        description="任意兼容 OpenAI /chat/completions 的自建 vLLM、中转站或企业私有模型网关",
    )


class AzureOpenAIAdapter(BaseProviderAdapter):
    """Microsoft Azure OpenAI Service 适配器（api-key Header + /openai/deployments/{deployment} 路径）"""

    preset = ProviderPreset(
        adapter_type="azure_openai",
        label="Azure OpenAI",
        default_base_url="https://your-resource.openai.azure.com",
        requires_api_key=True,
        suggested_models=["gpt-4o", "gpt-4o-mini", "text-embedding-3-small"],
        default_price_in=18.0,
        default_price_out=72.0,
        description="微软 Azure OpenAI 托管服务（upstream_model 填 Deployment 名称，Base URL 可附带 ?api-version=2024-10-21）",
    )

    def build_headers(self, provider: Provider, api_key_str: str) -> dict[str, str]:
        headers = super().build_headers(provider, "")
        if api_key_str and api_key_str.strip():
            headers["api-key"] = api_key_str.strip()
        return headers

    def _azure_deployment_url(self, provider: Provider, upstream_model: str, suffix: str) -> str:
        from urllib.parse import parse_qsl, quote, urlencode

        base = self.normalize_base_url(provider.base_url or self.preset.default_base_url)
        parts = urlsplit(base)
        q_pairs = dict(parse_qsl(parts.query))
        q_pairs.setdefault("api-version", "2024-10-21")
        dep = quote((upstream_model or "default").strip(), safe="")
        base_path = (parts.path or "").rstrip("/")
        if "/openai/deployments/" in base_path:
            new_path = base_path + suffix
        else:
            new_path = f"{base_path}/openai/deployments/{dep}{suffix}"
        return urlunsplit((parts.scheme, parts.netloc, new_path, urlencode(q_pairs), ""))

    def chat_endpoint(self, provider: Provider, upstream_model: str = "", *, stream: bool = False) -> str:
        return self._azure_deployment_url(provider, upstream_model, "/chat/completions")

    def embeddings_endpoint(self, provider: Provider, upstream_model: str = "") -> str:
        return self._azure_deployment_url(provider, upstream_model, "/embeddings")


class GeminiAdapter(BaseProviderAdapter):
    """Google Gemini 原生 REST API 适配器（x-goog-api-key + :generateContent / :streamGenerateContent）"""

    preset = ProviderPreset(
        adapter_type="gemini",
        label="Google Gemini (原生)",
        default_base_url="https://generativelanguage.googleapis.com/v1beta",
        requires_api_key=True,
        suggested_models=["gemini-2.5-pro", "gemini-2.5-flash", "gemini-2.0-flash"],
        default_price_in=1.0,
        default_price_out=4.0,
        description="Google AI Studio / Gemini 原生协议（自动完成 OpenAI ↔ Gemini 双向消息与工具调用转换）",
    )

    def build_headers(self, provider: Provider, api_key_str: str) -> dict[str, str]:
        headers = super().build_headers(provider, "")
        if api_key_str and api_key_str.strip():
            headers["x-goog-api-key"] = api_key_str.strip()
        return headers

    def chat_endpoint(self, provider: Provider, upstream_model: str = "", *, stream: bool = False) -> str:
        from urllib.parse import quote

        model_id = (upstream_model or "gemini-2.5-flash").strip()
        if model_id.startswith("models/"):
            model_id = model_id[len("models/") :]
        base = self.normalize_base_url(provider.base_url or self.preset.default_base_url)
        parts = urlsplit(base)
        action = "streamGenerateContent" if stream else "generateContent"
        new_path = f"{(parts.path or '').rstrip('/')}/models/{quote(model_id, safe='-_.')}:{action}"
        query = "alt=sse" if stream else parts.query
        return urlunsplit((parts.scheme, parts.netloc, new_path, query, ""))


class AwsBedrockAdapter(BaseProviderAdapter):
    """AWS Bedrock Converse API 零 SDK 原生适配器（纯异步 SigV4 签名，Key 格式 AK:SK 或 AK:SK:region）"""

    preset = ProviderPreset(
        adapter_type="aws_bedrock",
        label="AWS Bedrock (Converse)",
        default_base_url="https://bedrock-runtime.us-east-1.amazonaws.com",
        requires_api_key=True,
        suggested_models=[
            "anthropic.claude-3-5-sonnet-20241022-v2:0",
            "amazon.nova-pro-v1:0",
            "meta.llama3-3-70b-instruct-v1:0",
        ],
        default_price_in=20.0,
        default_price_out=100.0,
        description="AWS Bedrock Converse 原生接口（API Key 按 ACCESS_KEY:SECRET_KEY[:region] 填写，自动 SigV4 签名）",
    )

    def chat_endpoint(self, provider: Provider, upstream_model: str = "", *, stream: bool = False) -> str:
        from urllib.parse import quote

        base = self.normalize_base_url(provider.base_url or self.preset.default_base_url)
        parts = urlsplit(base)
        mid = quote((upstream_model or "amazon.nova-pro-v1:0").strip(), safe="-_.")
        new_path = f"{(parts.path or '').rstrip('/')}/model/{mid}/converse"
        return urlunsplit((parts.scheme, parts.netloc, new_path, "", ""))


class MockProviderAdapter(BaseProviderAdapter):
    preset = ProviderPreset(
        adapter_type="mock",
        label="内置 Mock 演示供应商",
        default_base_url="mock://omnigate-local",
        requires_api_key=False,
        suggested_models=["chat-smart", "chat-fast"],
        default_price_in=2.0,
        default_price_out=8.0,
        description="零外部 Key 即可演示多 Key 绑定、429 切备用 Key、脱敏与缓存",
    )


class ProviderAdapterRegistry:
    def __init__(self) -> None:
        self._adapters: dict[str, BaseProviderAdapter] = {}

    def register(self, adapter: BaseProviderAdapter) -> None:
        self._adapters[adapter.preset.adapter_type] = adapter

    def get(self, adapter_type: str) -> BaseProviderAdapter:
        return self._adapters.get(adapter_type) or self._adapters["custom_openai"]

    def list_presets(self) -> list[dict[str, Any]]:
        return [a.preset.to_dict() for a in self._adapters.values()]


provider_registry = ProviderAdapterRegistry()
for _adapter in [
    DeepSeekAdapter(),
    AliyunDashScopeAdapter(),
    ZhipuAdapter(),
    MoonshotAdapter(),
    VolcengineAdapter(),
    AzureOpenAIAdapter(),
    GeminiAdapter(),
    AwsBedrockAdapter(),
    OllamaAdapter(),
    CustomOpenAIAdapter(),
    MockProviderAdapter(),
]:
    provider_registry.register(_adapter)
