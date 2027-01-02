from __future__ import annotations

from abc import ABC
from typing import Any


class BaseInboundProtocolPlugin(ABC):
    """Pluggable inbound protocol adapter contract (symmetrical with outbound ProviderAdapter).

    Built-in protocols describe OmniGate's native ingress surfaces; external plugins loaded from
    `plugins_ext/*.py` can subclass `BaseInboundProtocolPlugin` and implement `normalize_request`
    and `format_response` to accept custom vendor schemas at `POST /v1/protocols/{name}` through
    the full 6-stage microkernel pipeline without touching core gateway code.
    """

    name: str = ""
    title: str = ""
    protocol_family: str = "custom"  # openai | anthropic | gemini | realtime | custom
    endpoints: list[str] = []
    transport: str = "http"  # http | sse | websocket
    streaming_supported: bool = False
    multimodal_supported: bool = False
    description: str = ""

    def normalize_request(
        self,
        body: dict[str, Any],
        headers: dict[str, str],
    ) -> dict[str, Any]:
        """Convert custom inbound JSON body into canonical OpenAI-style chat/request fields.

        Expected return keys:
          - model (str): logical model name
          - messages (list[dict]): OpenAI chat messages
          - stream (bool, optional): defaults to False
          - temperature / max_tokens (optional)
          - extra_params (dict, optional)
          - billing_metrics (dict, optional): pre-extracted multimodal metrics (e.g. duration_sec, resolution)
        """
        messages = body.get("messages")
        if not isinstance(messages, list):
            prompt = str(body.get("prompt") or body.get("input") or "")
            messages = [{"role": "user", "content": prompt}] if prompt else []
        return {
            "model": str(body.get("model") or "").strip(),
            "messages": messages,
            "stream": bool(body.get("stream", False)),
            "temperature": body.get("temperature"),
            "max_tokens": body.get("max_tokens"),
            "extra_params": {},
            "billing_metrics": {},
        }

    def format_response(
        self,
        *,
        request_id: str,
        model: str,
        content: str,
        reasoning: str,
        tool_calls: list[dict[str, Any]],
        prompt_tokens: int,
        completion_tokens: int,
        cost_cny: float,
        finish_reason: str,
    ) -> dict[str, Any]:
        """Format canonical gateway output into the protocol's wire JSON shape."""
        return {
            "id": request_id,
            "protocol": self.name,
            "model": model,
            "output": content,
            "reasoning": reasoning,
            "tool_calls": tool_calls,
            "finish_reason": finish_reason or "stop",
            "usage": {
                "prompt_tokens": prompt_tokens,
                "completion_tokens": completion_tokens,
                "total_tokens": prompt_tokens + completion_tokens,
            },
            "cost_cny": round(cost_cny, 6),
        }

    def format_stream_chunk(
        self,
        *,
        request_id: str,
        model: str,
        delta_content: str,
        delta_reasoning: str = "",
        tool_calls: list[dict[str, Any]] | None = None,
        finish_reason: str | None = None,
    ) -> dict[str, Any] | None:
        """Format a streaming SSE delta into the protocol's wire JSON shape (override for custom SSE protocols)."""
        payload: dict[str, Any] = {
            "id": request_id,
            "protocol": self.name,
            "model": model,
            "delta": delta_content,
        }
        if delta_reasoning:
            payload["reasoning"] = delta_reasoning
        if tool_calls:
            payload["tool_calls"] = tool_calls
        if finish_reason:
            payload["finish_reason"] = finish_reason
        return payload

    def to_metadata(self, *, is_external: bool = False) -> dict[str, Any]:
        return {
            "name": self.name,
            "title": self.title or self.name,
            "protocol_family": self.protocol_family,
            "endpoints": list(self.endpoints) if self.endpoints else [f"/v1/protocols/{self.name}"],
            "transport": self.transport,
            "streaming_supported": self.streaming_supported,
            "multimodal_supported": self.multimodal_supported,
            "description": self.description,
            "is_external": is_external,
            "custom_dispatch": is_external,
        }


class _BuiltinInboundSpec(BaseInboundProtocolPlugin):
    def __init__(
        self,
        *,
        name: str,
        title: str,
        protocol_family: str,
        endpoints: list[str],
        transport: str,
        streaming_supported: bool,
        multimodal_supported: bool,
        description: str,
    ) -> None:
        self.name = name
        self.title = title
        self.protocol_family = protocol_family
        self.endpoints = endpoints
        self.transport = transport
        self.streaming_supported = streaming_supported
        self.multimodal_supported = multimodal_supported
        self.description = description


class InboundProtocolRegistry:
    """Registry for built-in and hot-reloaded external inbound protocol plugins."""

    def __init__(self) -> None:
        self._plugins: dict[str, BaseInboundProtocolPlugin] = {}
        self._external_names: set[str] = set()
        self._register_builtins()

    def _register_builtins(self) -> None:
        builtins = [
            _BuiltinInboundSpec(
                name="openai_chat",
                title="OpenAI Chat Completions",
                protocol_family="openai",
                endpoints=["/v1/chat/completions", "/v1/models"],
                transport="sse",
                streaming_supported=True,
                multimodal_supported=True,
                description="标准 OpenAI 对话、视觉多模态、Tools 与深度思考协议。",
            ),
            _BuiltinInboundSpec(
                name="openai_responses",
                title="OpenAI Responses API",
                protocol_family="openai",
                endpoints=["/v1/responses"],
                transport="sse",
                streaming_supported=True,
                multimodal_supported=True,
                description="新一代 OpenAI Agent Responses 协议（支持流式与工具编排）。",
            ),
            _BuiltinInboundSpec(
                name="openai_embeddings",
                title="OpenAI Embeddings",
                protocol_family="openai",
                endpoints=["/v1/embeddings"],
                transport="http",
                streaming_supported=False,
                multimodal_supported=False,
                description="文本向量化协议（兼容 Azure OpenAI 部署路由）。",
            ),
            _BuiltinInboundSpec(
                name="openai_images",
                title="OpenAI Image Generation",
                protocol_family="openai",
                endpoints=["/v1/images/generations"],
                transport="http",
                streaming_supported=False,
                multimodal_supported=True,
                description="文生图协议（自动按张 / 分辨率 / 质量矩阵精准计费）。",
            ),
            _BuiltinInboundSpec(
                name="openai_videos_async",
                title="Sync / Async Multimodal Video & Task API",
                protocol_family="openai",
                endpoints=[
                    "/v1/videos/generations",
                    "/v1/videos/generations/{task_id}",
                    "/v1/tasks/{task_id}",
                ],
                transport="http",
                streaming_supported=False,
                multimodal_supported=True,
                description="同步/异步多模态视频与长任务协议（支持两阶段 CAS 预扣结算、轮询与取消退款）。",
            ),
            _BuiltinInboundSpec(
                name="openai_audio_tts",
                title="OpenAI Audio Speech (TTS)",
                protocol_family="openai",
                endpoints=["/v1/audio/speech"],
                transport="http",
                streaming_supported=False,
                multimodal_supported=True,
                description="语音合成协议（自动按万字符精准计费）。",
            ),
            _BuiltinInboundSpec(
                name="openai_audio_stt",
                title="OpenAI Audio Transcriptions (STT)",
                protocol_family="openai",
                endpoints=["/v1/audio/transcriptions"],
                transport="http",
                streaming_supported=False,
                multimodal_supported=True,
                description="语音识别协议（自动解析音频时长按分钟计费）。",
            ),
            _BuiltinInboundSpec(
                name="anthropic_messages",
                title="Anthropic Messages",
                protocol_family="anthropic",
                endpoints=["/v1/messages"],
                transport="sse",
                streaming_supported=True,
                multimodal_supported=True,
                description="原生 Anthropic Claude / Claude Code 协议（含 Thinking 与 Prompt Caching）。",
            ),
            _BuiltinInboundSpec(
                name="gemini_generate",
                title="Google Gemini GenerateContent",
                protocol_family="gemini",
                endpoints=[
                    "/v1beta/models/{model}:generateContent",
                    "/v1beta/models/{model}:streamGenerateContent",
                ],
                transport="sse",
                streaming_supported=True,
                multimodal_supported=True,
                description="原生 Google Gemini REST / SSE 协议（含多轮 Function Calling）。",
            ),
            _BuiltinInboundSpec(
                name="openai_realtime_ws",
                title="OpenAI Realtime WebSocket",
                protocol_family="realtime",
                endpoints=["/v1/realtime"],
                transport="websocket",
                streaming_supported=True,
                multimodal_supported=True,
                description="双向低延迟实时语音 WebSocket 协议（四层流控 + 周期增量计费与即刻熔断）。",
            ),
            _BuiltinInboundSpec(
                name="openai_batches",
                title="OpenAI Offline Batches",
                protocol_family="openai",
                endpoints=["/v1/batches"],
                transport="http",
                streaming_supported=False,
                multimodal_supported=False,
                description="异步离线批量推理与高低峰错峰调度协议。",
            ),
        ]
        for spec in builtins:
            self._plugins[spec.name] = spec

    def register(self, plugin: BaseInboundProtocolPlugin, *, external: bool = True) -> None:
        name = str(getattr(plugin, "name", "") or "").strip()
        if not name:
            raise ValueError("入站协议插件必须定义非空 name")
        if name in self._plugins and name not in self._external_names:
            raise ValueError(f"安全策略拦截：外部协议插件禁止覆盖内置协议「{name}」")
        self._plugins[name] = plugin
        if external:
            self._external_names.add(name)
        else:
            self._external_names.discard(name)

    def unregister_external(self) -> None:
        for name in list(self._external_names):
            self._plugins.pop(name, None)
        self._external_names.clear()

    def get(self, name: str) -> BaseInboundProtocolPlugin | None:
        return self._plugins.get((name or "").strip())

    def is_external(self, name: str) -> bool:
        return name in self._external_names

    def list_protocols(self) -> list[dict[str, Any]]:
        return [
            p.to_metadata(is_external=(name in self._external_names))
            for name, p in self._plugins.items()
        ]


inbound_protocol_registry = InboundProtocolRegistry()


def register_inbound_protocol_plugin(plugin: BaseInboundProtocolPlugin, *, external: bool = True) -> None:
    """Public helper for external plugins_ext/*.py files to register a custom inbound protocol."""
    inbound_protocol_registry.register(plugin, external=external)
