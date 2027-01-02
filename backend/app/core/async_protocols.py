from __future__ import annotations

import copy
import json
import math
from typing import Any

from app.core.billing_rules import resolve_dotted_path
from app.core.providers import (
    _BLOCKED_TRANSPORT_HEADERS,
    parse_endpoint_overrides,
    provider_registry,
    resolve_lifecycle_url,
    validate_endpoint_override,
)
from app.core.security import canonical_http_origin, validate_upstream_base_url_async
from app.db.models import Provider

VALID_EXECUTION_MODES = frozenset({"sync", "async"})
VALID_RESPONSE_MODES = frozenset({"normalized", "passthrough"})
VALID_WAIT_MODES = frozenset({"async_only", "sync_wait"})
VALID_HTTP_METHODS = frozenset({"GET", "POST", "PUT", "DELETE"})
CANONICAL_TASK_STATUSES = frozenset({"queued", "running", "succeeded", "failed", "canceled", "expired"})
TERMINAL_TASK_STATUSES = frozenset({"succeeded", "failed", "canceled", "expired"})

DEFAULT_EXTRACTORS: dict[str, list[Any]] = {
    "task_id": [
        "response.task_id",
        "response.id",
        "response.output.task_id",
        "response.data.task_id",
        "response.data.id",
        "response.Response.TaskId",
        "response.TaskId",
    ],
    "status": [
        "response.status|lower",
        "response.state|lower",
        "response.output.task_status|lower",
        "response.data.status|lower",
        "response.data.task_status|lower",
        "response.Response.Status|lower",
        "response.Status|lower",
    ],
    "progress": [
        "response.progress|int",
        "response.output.progress|int",
        "response.data.progress|int",
    ],
    "video_url": [
        "response.video_url",
        "response.output.video_url",
        "response.content.video_url",
        "response.data.video_url",
        "response.data.0.url",
        "response.creations.0.url",
        "response.data.task_result.videos.0.url",
        "response.output.results.0.url",
        "response.video.url",
    ],
    "file_id": [
        "response.file_id",
        "response.data.file_id",
        "response.output.file_id",
    ],
    "error_message": [
        "response.error.message",
        "response.error_message",
        "response.message",
        "response.output.message",
        "response.data.task_status_msg",
        "response.base_resp.status_msg",
    ],
    "poll_url": [
        "response.poll_url",
        "response.urls.get",
    ],
    "duration_sec": [
        "response.video_meta.duration|float",
        "response.duration|float",
        "response.output.duration|float",
        "response.data.duration|float",
        "response.data.task_result.videos.0.duration|float",
        "request.duration|float",
    ],
    "resolution": [
        "response.video_meta.resolution|lower",
        "response.resolution|lower",
        "response.output.resolution|lower",
        "response.data.resolution|lower",
        "request.resolution|lower",
        "request.size|lower",
    ],
    "video_tokens": [
        "response.usage.video_tokens|int",
        "response.usage.completion_tokens|int",
        "response.usage.total_tokens|int",
        "response.output.usage.video_tokens|int",
    ],
}

DEFAULT_STATUS_MAP: dict[str, str] = {
    "queued": "queued",
    "pending": "queued",
    "submitted": "queued",
    "created": "queued",
    "waiting": "queued",
    "wait": "queued",
    "init": "queued",
    "preparing": "queued",
    "queueing": "queued",
    "0": "queued",
    "running": "running",
    "processing": "running",
    "in_progress": "running",
    "generating": "running",
    "executing": "running",
    "1": "running",
    "2": "running",
    "succeeded": "succeeded",
    "success": "succeeded",
    "completed": "succeeded",
    "complete": "succeeded",
    "done": "succeeded",
    "finished": "succeeded",
    "succeed": "succeeded",
    "3": "succeeded",
    "failed": "failed",
    "fail": "failed",
    "error": "failed",
    "errored": "failed",
    "rejected": "failed",
    "timeout": "failed",
    "expired": "failed",
    "4": "failed",
    "canceled": "canceled",
    "cancelled": "canceled",
    "aborted": "canceled",
    "stopped": "canceled",
}


def _preset_entry(
    *,
    preset_id: str,
    label: str,
    vendor: str,
    description: str,
    submit: dict[str, Any],
    poll: dict[str, Any],
    cancel: dict[str, Any] | None = None,
    content: dict[str, Any] | None = None,
    extractors: dict[str, Any] | None = None,
    status_map: dict[str, str] | None = None,
    sample_submit_response: dict[str, Any] | None = None,
    sample_poll_response: dict[str, Any] | None = None,
    response_mode: str = "normalized",
    wait_mode: str = "async_only",
    sync_wait_timeout_sec: int = 30,
    poll_interval_sec: int = 2,
    task_ttl_sec: int = 86400,
    min_async_reserve_cny: float = 0.5,
    omit_model_field: bool = False,
) -> dict[str, Any]:
    return {
        "id": preset_id,
        "label": label,
        "vendor": vendor,
        "description": description,
        "sample_submit_response": copy.deepcopy(sample_submit_response or {}),
        "sample_poll_response": copy.deepcopy(sample_poll_response or {}),
        "execution_config": {
            "execution_mode": "async",
            "protocol_preset": preset_id,
            "response_mode": response_mode,
            "wait_mode": wait_mode,
            "sync_wait_timeout_sec": sync_wait_timeout_sec,
            "poll_interval_sec": poll_interval_sec,
            "task_ttl_sec": task_ttl_sec,
            "min_async_reserve_cny": min_async_reserve_cny,
            "omit_model_field": omit_model_field,
            "submit": {
                "method": submit.get("method", "POST"),
                "url": submit.get("url", ""),
                "headers": copy.deepcopy(submit.get("headers") or {}),
            },
            "poll": {
                "method": poll.get("method", "GET"),
                "url": poll.get("url", ""),
                "headers": copy.deepcopy(poll.get("headers") or {}),
                "body_template": copy.deepcopy(poll.get("body_template")),
            },
            "cancel": {
                "method": (cancel or {}).get("method", "POST"),
                "url": (cancel or {}).get("url", ""),
                "headers": copy.deepcopy((cancel or {}).get("headers") or {}),
                "body_template": copy.deepcopy((cancel or {}).get("body_template")),
            },
            "content": {
                "method": (content or {}).get("method", "GET"),
                "url": (content or {}).get("url", ""),
                "headers": copy.deepcopy((content or {}).get("headers") or {}),
            },
            "extractors": copy.deepcopy(extractors) if extractors else copy.deepcopy(DEFAULT_EXTRACTORS),
            "status_map": copy.deepcopy(status_map) if status_map else {},
        },
    }


ASYNC_PROTOCOL_PRESETS: list[dict[str, Any]] = [
    _preset_entry(
        preset_id="tencent_tokenhub_vidu",
        label="腾讯 TokenHub · Vidu 异步视频",
        vendor="腾讯云 TokenHub",
        description="Vidu 多能力端点（图生视频/参考生视频/首尾帧）共享 /v1/videos/tasks/{task_id} 轮询与取消。",
        submit={"method": "POST", "url": "/v1/vidu/img2video", "headers": {}},
        poll={"method": "GET", "url": "/v1/videos/tasks/{task_id}", "headers": {}},
        cancel={"method": "POST", "url": "/v1/videos/tasks/{task_id}/cancel", "headers": {}},
        extractors={
            **DEFAULT_EXTRACTORS,
            "task_id": ["response.task_id", "response.id", "response.data.task_id"],
            "status": ["response.state|lower", "response.status|lower", "response.data.state|lower"],
            "video_url": ["response.creations.0.url", "response.data.0.url", "response.video_url"],
        },
        sample_submit_response={
            "task_id": "vidu_task_884210",
            "state": "created",
            "model": "viduq1",
            "created_at": "2026-03-01T10:00:00Z",
        },
        sample_poll_response={
            "task_id": "vidu_task_884210",
            "state": "success",
            "progress": 100,
            "creations": [
                {
                    "id": "vidu_creation_01",
                    "url": "https://cdn.tokenhub.tencentcloud.com/vidu/vidu_task_884210.mp4",
                    "cover_url": "https://cdn.tokenhub.tencentcloud.com/vidu/vidu_task_884210.jpg",
                }
            ],
            "video_meta": {"duration": 5, "resolution": "1080p"},
            "usage": {"video_tokens": 250000, "total_tokens": 250000},
        },
    ),
    _preset_entry(
        preset_id="tencent_tokenhub_hunyuan",
        label="腾讯 TokenHub · 混元视频",
        vendor="腾讯云 TokenHub",
        description="腾讯混元文生/图生视频异步任务协议，自动提取分辨率、时长与视频 Token 计费。",
        submit={"method": "POST", "url": "/v1/videos/generations", "headers": {}},
        poll={"method": "GET", "url": "/v1/videos/generations/{task_id}", "headers": {}},
        cancel={"method": "POST", "url": "/v1/videos/generations/{task_id}/cancel", "headers": {}},
        sample_submit_response={
            "task_id": "hy_vid_990123",
            "status": "queued",
            "model": "hunyuan-video",
            "created": 1740823200,
        },
        sample_poll_response={
            "task_id": "hy_vid_990123",
            "status": "succeeded",
            "progress": 100,
            "data": [{"url": "https://cdn.tokenhub.tencentcloud.com/hunyuan/hy_vid_990123.mp4"}],
            "video_meta": {"duration": 5, "resolution": "720p"},
            "usage": {"video_tokens": 125000, "total_tokens": 125000},
        },
    ),
    _preset_entry(
        preset_id="dashscope_wanx_async",
        label="阿里云百炼 · 通义万相 Wanx",
        vendor="阿里云 DashScope",
        description="提交时自动注入 X-DashScope-Async: enable 请求头，并通过 GET /api/v1/tasks/{task_id} 轮询。",
        submit={
            "method": "POST",
            "url": "/api/v1/services/aigc/video-generation/video-synthesis",
            "headers": {"X-DashScope-Async": "enable"},
        },
        poll={"method": "GET", "url": "/api/v1/tasks/{task_id}", "headers": {}},
        cancel={"method": "POST", "url": "/api/v1/tasks/{task_id}/cancel", "headers": {}},
        extractors={
            **DEFAULT_EXTRACTORS,
            "task_id": ["response.output.task_id", "response.task_id", "response.id"],
            "status": ["response.output.task_status|lower", "response.status|lower"],
            "video_url": ["response.output.video_url", "response.output.results.0.url", "response.video_url"],
            "error_message": ["response.output.message", "response.message", "response.code"],
        },
        sample_submit_response={
            "request_id": "ds-req-20260301-001",
            "output": {
                "task_id": "ds_wanx_task_773109",
                "task_status": "PENDING",
            },
        },
        sample_poll_response={
            "request_id": "ds-req-20260301-002",
            "output": {
                "task_id": "ds_wanx_task_773109",
                "task_status": "SUCCEEDED",
                "video_url": "https://dashscope-result-bj.oss-cn-beijing.aliyuncs.com/wanx/ds_wanx_task_773109.mp4",
                "duration": 5,
                "resolution": "720p",
            },
            "usage": {"video_tokens": 120000},
        },
    ),
    _preset_entry(
        preset_id="volcengine_ark_video",
        label="火山方舟 · Seedance",
        vendor="火山引擎 Ark",
        description="火山方舟视频内容生成任务接口，使用 POST /api/v3/contents/generations/tasks 与 DELETE 取消。",
        submit={"method": "POST", "url": "/api/v3/contents/generations/tasks", "headers": {}},
        poll={"method": "GET", "url": "/api/v3/contents/generations/tasks/{task_id}", "headers": {}},
        cancel={"method": "DELETE", "url": "/api/v3/contents/generations/tasks/{task_id}", "headers": {}},
        extractors={
            **DEFAULT_EXTRACTORS,
            "task_id": ["response.id", "response.task_id"],
            "status": ["response.status|lower"],
            "video_url": ["response.content.video_url", "response.video_url", "response.data.0.url"],
        },
        sample_submit_response={
            "id": "cgt-20260301100000-ark98",
            "status": "queued",
            "model": "doubao-seedance-1-0-pro-250528",
        },
        sample_poll_response={
            "id": "cgt-20260301100000-ark98",
            "model": "doubao-seedance-1-0-pro-250528",
            "status": "succeeded",
            "content": {
                "video_url": "https://ark-content-generation.tos-cn-beijing.volces.com/cgt-20260301100000-ark98.mp4",
            },
            "duration": 5,
            "resolution": "1080p",
            "usage": {"completion_tokens": 240000, "total_tokens": 240000},
        },
    ),
    _preset_entry(
        preset_id="kling_video_async",
        label="可灵 Kling 视频",
        vendor="快手可灵 Kling",
        description="可灵文生/图生视频异步协议，提取 data.task_id、data.task_status 与 task_result.videos.0.url。",
        submit={"method": "POST", "url": "/v1/videos/text2video", "headers": {}},
        poll={"method": "GET", "url": "/v1/videos/text2video/{task_id}", "headers": {}},
        cancel={"method": "POST", "url": "/v1/videos/text2video/{task_id}/cancel", "headers": {}},
        extractors={
            **DEFAULT_EXTRACTORS,
            "task_id": ["response.data.task_id", "response.task_id", "response.id"],
            "status": ["response.data.task_status|lower", "response.status|lower"],
            "video_url": ["response.data.task_result.videos.0.url", "response.video_url"],
            "error_message": ["response.data.task_status_msg", "response.message"],
        },
        sample_submit_response={
            "code": 0,
            "message": "",
            "request_id": "kling-req-001",
            "data": {
                "task_id": "kling_7428195601",
                "task_status": "submitted",
            },
        },
        sample_poll_response={
            "code": 0,
            "message": "",
            "request_id": "kling-req-002",
            "data": {
                "task_id": "kling_7428195601",
                "task_status": "succeed",
                "task_status_msg": "",
                "task_result": {
                    "videos": [
                        {
                            "id": "kling_vid_01",
                            "url": "https://cdn.klingai.com/bs2/upload-ylab-stunt/kling_7428195601.mp4",
                            "duration": "5.0",
                        }
                    ]
                },
            },
        },
    ),
    _preset_entry(
        preset_id="minimax_video_async",
        label="MiniMax 海螺视频",
        vendor="MiniMax",
        description="MiniMax 异步视频生成协议，通过 GET /v1/query/video_generation?task_id={task_id} 轮询并提取 file_id。",
        submit={"method": "POST", "url": "/v1/video_generation", "headers": {}},
        poll={"method": "GET", "url": "/v1/query/video_generation?task_id={task_id}", "headers": {}},
        cancel={"method": "POST", "url": "", "headers": {}},
        content={"method": "GET", "url": "/v1/files/retrieve?file_id={file_id}", "headers": {}},
        extractors={
            **DEFAULT_EXTRACTORS,
            "task_id": ["response.task_id", "response.id"],
            "status": ["response.status|lower"],
            "file_id": ["response.file_id", "response.data.file_id"],
            "error_message": ["response.base_resp.status_msg", "response.message"],
        },
        sample_submit_response={
            "task_id": "234567890123456",
            "status": "Queueing",
            "base_resp": {"status_code": 0, "status_msg": ""},
        },
        sample_poll_response={
            "task_id": "234567890123456",
            "status": "Success",
            "file_id": "file_minimax_998877",
            "video_width": 1280,
            "video_height": 720,
            "duration": 6,
            "resolution": "720p",
            "base_resp": {"status_code": 0, "status_msg": ""},
        },
    ),
    _preset_entry(
        preset_id="openai_videos_async",
        label="OpenAI Videos 标准异步",
        vendor="OpenAI",
        description="兼容 OpenAI Videos 异步任务标准（POST /v1/videos、GET /v1/videos/{task_id}、DELETE 取消）。",
        submit={"method": "POST", "url": "/v1/videos", "headers": {}},
        poll={"method": "GET", "url": "/v1/videos/{task_id}", "headers": {}},
        cancel={"method": "DELETE", "url": "/v1/videos/{task_id}", "headers": {}},
        content={"method": "GET", "url": "/v1/videos/{task_id}/content", "headers": {}},
        sample_submit_response={
            "id": "video_67c8a1f2e3d40001",
            "object": "video",
            "model": "sora-2",
            "status": "queued",
            "progress": 0,
        },
        sample_poll_response={
            "id": "video_67c8a1f2e3d40001",
            "object": "video",
            "model": "sora-2",
            "status": "completed",
            "progress": 100,
            "video_url": "https://api.openai.com/v1/videos/video_67c8a1f2e3d40001/content",
            "duration": 8,
            "resolution": "1080p",
        },
    ),
    _preset_entry(
        preset_id="custom_async",
        label="自定义异步 HTTP 协议",
        vendor="自定义",
        description="完全自定义提交 / 轮询 / 取消端点、请求方法、请求头、JSON 提取路径与状态映射。",
        submit={"method": "POST", "url": "/v1/videos/generations", "headers": {}},
        poll={"method": "GET", "url": "/v1/videos/generations/{task_id}", "headers": {}},
        cancel={"method": "POST", "url": "", "headers": {}},
        sample_submit_response={
            "task_id": "custom_task_20260301_001",
            "status": "queued",
            "progress": 0,
        },
        sample_poll_response={
            "task_id": "custom_task_20260301_001",
            "status": "succeeded",
            "progress": 100,
            "video_url": "https://cdn.example.com/videos/custom_task_20260301_001.mp4",
            "duration": 5,
            "resolution": "720p",
            "usage": {"video_tokens": 125000},
        },
    ),
]

ASYNC_PROTOCOL_PRESET_MAP: dict[str, dict[str, Any]] = {p["id"]: p for p in ASYNC_PROTOCOL_PRESETS}


def list_async_protocol_presets() -> list[dict[str, Any]]:
    """Return a deep copy of all built-in async protocol presets including vendor dry-run samples."""
    return copy.deepcopy(ASYNC_PROTOCOL_PRESETS)


SKU_FAMILY_TEMPLATES: list[dict[str, Any]] = [
    {
        "id": "tencent_tokenhub_vidu",
        "label": "腾讯 TokenHub · Vidu Q1 视频家族（3 个能力 SKU）",
        "vendor": "腾讯云 TokenHub",
        "protocol_preset": "tencent_tokenhub_vidu",
        "description": "同一上游模型 viduq1 按能力拆分为图生视频、参考生视频、首尾帧 3 个独立模型 SKU，共享任务轮询与取消端点。",
        "skus": [
            {
                "model_name": "viduq1-img2video",
                "upstream_model": "viduq1",
                "capability_label": "图生视频 (img2video)",
                "upstream_endpoint_override": "/v1/vidu/img2video",
                "input_modalities": ["text", "image"],
                "output_modalities": ["video"],
                "execution_config": {
                    "execution_mode": "async",
                    "protocol_preset": "tencent_tokenhub_vidu",
                    "submit": {"method": "POST", "url": "/v1/vidu/img2video", "headers": {}},
                    "poll": {"method": "GET", "url": "/v1/videos/tasks/{task_id}", "headers": {}},
                    "cancel": {"method": "POST", "url": "/v1/videos/tasks/{task_id}/cancel", "headers": {}},
                },
            },
            {
                "model_name": "viduq1-reference2video",
                "upstream_model": "viduq1",
                "capability_label": "参考生视频 (reference2video)",
                "upstream_endpoint_override": "/v1/vidu/reference2video",
                "input_modalities": ["text", "image"],
                "output_modalities": ["video"],
                "execution_config": {
                    "execution_mode": "async",
                    "protocol_preset": "tencent_tokenhub_vidu",
                    "submit": {"method": "POST", "url": "/v1/vidu/reference2video", "headers": {}},
                    "poll": {"method": "GET", "url": "/v1/videos/tasks/{task_id}", "headers": {}},
                    "cancel": {"method": "POST", "url": "/v1/videos/tasks/{task_id}/cancel", "headers": {}},
                },
            },
            {
                "model_name": "viduq1-start-end2video",
                "upstream_model": "viduq1",
                "capability_label": "首尾帧生视频 (start-end2video)",
                "upstream_endpoint_override": "/v1/vidu/start-end2video",
                "input_modalities": ["text", "image"],
                "output_modalities": ["video"],
                "execution_config": {
                    "execution_mode": "async",
                    "protocol_preset": "tencent_tokenhub_vidu",
                    "submit": {"method": "POST", "url": "/v1/vidu/start-end2video", "headers": {}},
                    "poll": {"method": "GET", "url": "/v1/videos/tasks/{task_id}", "headers": {}},
                    "cancel": {"method": "POST", "url": "/v1/videos/tasks/{task_id}/cancel", "headers": {}},
                },
            },
        ],
    },
    {
        "id": "tencent_tokenhub_hunyuan",
        "label": "腾讯 TokenHub · 混元视频家族（2 个能力 SKU）",
        "vendor": "腾讯云 TokenHub",
        "protocol_preset": "tencent_tokenhub_hunyuan",
        "description": "混元文生视频与图生视频两个能力 SKU，各自独立路由与多维计费。",
        "skus": [
            {
                "model_name": "hunyuan-video-t2v",
                "upstream_model": "hunyuan-video",
                "capability_label": "文生视频 (t2v)",
                "upstream_endpoint_override": "/v1/videos/text2video",
                "input_modalities": ["text"],
                "output_modalities": ["video"],
                "execution_config": {
                    "execution_mode": "async",
                    "protocol_preset": "tencent_tokenhub_hunyuan",
                    "submit": {"method": "POST", "url": "/v1/videos/text2video", "headers": {}},
                    "poll": {"method": "GET", "url": "/v1/videos/generations/{task_id}", "headers": {}},
                    "cancel": {"method": "POST", "url": "/v1/videos/generations/{task_id}/cancel", "headers": {}},
                },
            },
            {
                "model_name": "hunyuan-video-i2v",
                "upstream_model": "hunyuan-video",
                "capability_label": "图生视频 (i2v)",
                "upstream_endpoint_override": "/v1/videos/image2video",
                "input_modalities": ["text", "image"],
                "output_modalities": ["video"],
                "execution_config": {
                    "execution_mode": "async",
                    "protocol_preset": "tencent_tokenhub_hunyuan",
                    "submit": {"method": "POST", "url": "/v1/videos/image2video", "headers": {}},
                    "poll": {"method": "GET", "url": "/v1/videos/generations/{task_id}", "headers": {}},
                    "cancel": {"method": "POST", "url": "/v1/videos/generations/{task_id}/cancel", "headers": {}},
                },
            },
        ],
    },
    {
        "id": "dashscope_wanx",
        "label": "阿里云百炼 · 通义万相 Wanx 2.1（2 个能力 SKU）",
        "vendor": "阿里云 DashScope",
        "protocol_preset": "dashscope_wanx_async",
        "description": "通义万相文生视频与图生视频，自动携带 X-DashScope-Async: enable 并轮询 /api/v1/tasks/{task_id}。",
        "skus": [
            {
                "model_name": "wanx2.1-t2v-turbo",
                "upstream_model": "wanx2.1-t2v-turbo",
                "capability_label": "文生视频 Turbo",
                "upstream_endpoint_override": "/api/v1/services/aigc/video-generation/video-synthesis",
                "input_modalities": ["text"],
                "output_modalities": ["video"],
                "execution_config": {
                    "execution_mode": "async",
                    "protocol_preset": "dashscope_wanx_async",
                    "submit": {
                        "method": "POST",
                        "url": "/api/v1/services/aigc/video-generation/video-synthesis",
                        "headers": {"X-DashScope-Async": "enable"},
                    },
                    "poll": {"method": "GET", "url": "/api/v1/tasks/{task_id}", "headers": {}},
                    "cancel": {"method": "POST", "url": "/api/v1/tasks/{task_id}/cancel", "headers": {}},
                },
            },
            {
                "model_name": "wanx2.1-i2v-turbo",
                "upstream_model": "wanx2.1-i2v-turbo",
                "capability_label": "图生视频 Turbo",
                "upstream_endpoint_override": "/api/v1/services/aigc/video-generation/video-synthesis",
                "input_modalities": ["text", "image"],
                "output_modalities": ["video"],
                "execution_config": {
                    "execution_mode": "async",
                    "protocol_preset": "dashscope_wanx_async",
                    "submit": {
                        "method": "POST",
                        "url": "/api/v1/services/aigc/video-generation/video-synthesis",
                        "headers": {"X-DashScope-Async": "enable"},
                    },
                    "poll": {"method": "GET", "url": "/api/v1/tasks/{task_id}", "headers": {}},
                    "cancel": {"method": "POST", "url": "/api/v1/tasks/{task_id}/cancel", "headers": {}},
                },
            },
        ],
    },
    {
        "id": "volcengine_seedance",
        "label": "火山方舟 · Seedance 视频生成（1 个 SKU）",
        "vendor": "火山引擎 Ark",
        "protocol_preset": "volcengine_ark_video",
        "description": "豆包 Seedance 1.0 Pro 异步任务协议，支持 DELETE 取消任务。",
        "skus": [
            {
                "model_name": "doubao-seedance-1-0-pro",
                "upstream_model": "doubao-seedance-1-0-pro-250528",
                "capability_label": "Seedance Pro 视频生成",
                "upstream_endpoint_override": "/api/v3/contents/generations/tasks",
                "input_modalities": ["text", "image"],
                "output_modalities": ["video"],
                "execution_config": {
                    "execution_mode": "async",
                    "protocol_preset": "volcengine_ark_video",
                    "submit": {"method": "POST", "url": "/api/v3/contents/generations/tasks", "headers": {}},
                    "poll": {"method": "GET", "url": "/api/v3/contents/generations/tasks/{task_id}", "headers": {}},
                    "cancel": {"method": "DELETE", "url": "/api/v3/contents/generations/tasks/{task_id}", "headers": {}},
                },
            },
        ],
    },
    {
        "id": "kling_video",
        "label": "可灵 Kling v2 视频家族（2 个能力 SKU）",
        "vendor": "快手可灵 Kling",
        "protocol_preset": "kling_video_async",
        "description": "可灵文生视频与图生视频两个独立 SKU，分别对应 /v1/videos/text2video 与 /v1/videos/image2video。",
        "skus": [
            {
                "model_name": "kling-v2-text2video",
                "upstream_model": "kling-v2-master",
                "capability_label": "文生视频 (text2video)",
                "upstream_endpoint_override": "/v1/videos/text2video",
                "input_modalities": ["text"],
                "output_modalities": ["video"],
                "execution_config": {
                    "execution_mode": "async",
                    "protocol_preset": "kling_video_async",
                    "submit": {"method": "POST", "url": "/v1/videos/text2video", "headers": {}},
                    "poll": {"method": "GET", "url": "/v1/videos/text2video/{task_id}", "headers": {}},
                    "cancel": {"method": "POST", "url": "/v1/videos/text2video/{task_id}/cancel", "headers": {}},
                },
            },
            {
                "model_name": "kling-v2-image2video",
                "upstream_model": "kling-v2-master",
                "capability_label": "图生视频 (image2video)",
                "upstream_endpoint_override": "/v1/videos/image2video",
                "input_modalities": ["text", "image"],
                "output_modalities": ["video"],
                "execution_config": {
                    "execution_mode": "async",
                    "protocol_preset": "kling_video_async",
                    "submit": {"method": "POST", "url": "/v1/videos/image2video", "headers": {}},
                    "poll": {"method": "GET", "url": "/v1/videos/image2video/{task_id}", "headers": {}},
                    "cancel": {"method": "POST", "url": "/v1/videos/image2video/{task_id}/cancel", "headers": {}},
                },
            },
        ],
    },
]

SKU_FAMILY_TEMPLATE_MAP: dict[str, dict[str, Any]] = {t["id"]: t for t in SKU_FAMILY_TEMPLATES}


def provider_allowed_origins(provider: Provider | None) -> set[tuple[str, str, int]]:
    """Collect trusted canonical HTTP origins declared on a Provider (base_url + absolute endpoint_overrides)."""
    origins: set[tuple[str, str, int]] = set()
    if provider is None:
        return origins
    base = (getattr(provider, "base_url", "") or "").strip()
    if base and base.lower().startswith(("http://", "https://", "ws://", "wss://")):
        origins.add(canonical_http_origin(base))
    for ov in parse_endpoint_overrides(getattr(provider, "endpoint_overrides_json", None)).values():
        if ov.lower().startswith(("http://", "https://", "ws://", "wss://")):
            origins.add(canonical_http_origin(ov))
    return origins


def is_origin_allowed_for_provider(
    url: str,
    provider: Provider | None,
    allow_origins: set[tuple[str, str, int]] | None = None,
) -> bool:
    if provider is not None and getattr(provider, "adapter_type", "") == "mock":
        return True
    origins = set(allow_origins) if allow_origins is not None else provider_allowed_origins(provider)
    if not origins:
        return True
    return canonical_http_origin(url) in origins


def parse_execution_config(raw: str | dict[str, Any] | None) -> dict[str, Any]:
    if raw is None:
        return {}
    if isinstance(raw, dict):
        return copy.deepcopy(raw)
    if isinstance(raw, str):
        s = raw.strip()
        if not s:
            return {}
        try:
            parsed = json.loads(s)
            return parsed if isinstance(parsed, dict) else {}
        except json.JSONDecodeError:
            return {}
    return {}


def _merge_stage_dict(base: dict[str, Any], override: Any) -> dict[str, Any]:
    out = copy.deepcopy(base)
    if not isinstance(override, dict):
        return out
    for k, v in override.items():
        if k == "headers" and isinstance(v, dict):
            merged_h = dict(out.get("headers") or {})
            merged_h.update(v)
            out["headers"] = merged_h
        elif v is not None:
            out[k] = copy.deepcopy(v)
    return out


def merge_preset_execution_config(config: dict[str, Any] | None) -> dict[str, Any]:
    """
    Merge user-supplied execution_config over its selected `protocol_preset` defaults.
    Returns a complete flat lifecycle config dict ready for runtime execution or simulation.
    """
    cfg = copy.deepcopy(config) if isinstance(config, dict) else {}
    preset_id = str(cfg.get("protocol_preset") or "").strip()
    preset = ASYNC_PROTOCOL_PRESET_MAP.get(preset_id)
    base = (
        copy.deepcopy(preset["execution_config"])
        if preset is not None
        else copy.deepcopy(ASYNC_PROTOCOL_PRESET_MAP["custom_async"]["execution_config"])
    )
    if not preset_id:
        base["protocol_preset"] = ""

    exec_mode = str(cfg.get("execution_mode") or "").strip().lower()
    if not exec_mode:
        exec_mode = "async" if preset is not None else "sync"
    base["execution_mode"] = exec_mode
    if preset_id:
        base["protocol_preset"] = preset_id

    for scalar_key in (
        "response_mode",
        "wait_mode",
        "sync_wait_timeout_sec",
        "poll_interval_sec",
        "task_ttl_sec",
        "min_async_reserve_cny",
        "omit_model_field",
    ):
        if scalar_key in cfg and cfg[scalar_key] is not None:
            base[scalar_key] = cfg[scalar_key]

    for stage in ("submit", "poll", "cancel", "content"):
        if stage in cfg and isinstance(cfg[stage], dict):
            base[stage] = _merge_stage_dict(base.get(stage) or {}, cfg[stage])

    if isinstance(cfg.get("extractors"), dict):
        merged_ext = copy.deepcopy(base.get("extractors") or DEFAULT_EXTRACTORS)
        merged_ext.update(copy.deepcopy(cfg["extractors"]))
        base["extractors"] = merged_ext
    elif "extractors" not in base:
        base["extractors"] = copy.deepcopy(DEFAULT_EXTRACTORS)

    merged_smap = dict(base.get("status_map") or {})
    if isinstance(cfg.get("status_map"), dict):
        for k, v in cfg["status_map"].items():
            if str(k).strip() and str(v).strip():
                merged_smap[str(k).strip().lower()] = str(v).strip().lower()
    base["status_map"] = merged_smap
    return base


def _validate_stage_headers(raw_headers: Any, stage_name: str) -> dict[str, str]:
    if raw_headers is None:
        return {}
    if not isinstance(raw_headers, dict):
        raise ValueError(f"{stage_name}.headers 必须是 JSON 对象")
    clean: dict[str, str] = {}
    for k, v in raw_headers.items():
        ks = str(k or "").strip()
        vs = "" if v is None else str(v)
        if not ks:
            continue
        if "\r" in ks or "\n" in ks or "\r" in vs or "\n" in vs:
            raise ValueError(f"{stage_name}.headers 中的请求头 '{ks}' 包含非法换行符")
        if ks.lower() in _BLOCKED_TRANSPORT_HEADERS:
            raise ValueError(f"{stage_name}.headers 禁止覆盖底层传输头 '{ks}'")
        clean[ks] = vs
    return clean


def _validate_stage_config(
    raw_stage: Any,
    *,
    stage_name: str,
    default_method: str,
    allow_task_placeholders: bool,
    provider: Provider | None,
    allow_origins: set[tuple[str, str, int]] | None,
) -> dict[str, Any]:
    if raw_stage is None:
        raw_stage = {}
    if not isinstance(raw_stage, dict):
        raise ValueError(f"execution_config.{stage_name} 必须是 JSON 对象")
    method = str(raw_stage.get("method") or default_method).strip().upper()
    if method not in VALID_HTTP_METHODS:
        raise ValueError(f"{stage_name}.method 仅支持 GET / POST / PUT / DELETE，收到：{method}")
    raw_url = str(raw_stage.get("url") or "").strip()
    clean_url = (
        validate_endpoint_override(
            raw_url,
            capability="videos",
            allow_task_placeholders=allow_task_placeholders,
        )
        if raw_url
        else ""
    )
    if clean_url and clean_url.lower().startswith(("http://", "https://")):
        if not is_origin_allowed_for_provider(clean_url, provider, allow_origins=allow_origins):
            raise ValueError(
                f"安全策略拦截：{stage_name}.url 绝对地址必须与归属供应商 Base URL 或接口覆盖同源"
            )
    headers = _validate_stage_headers(raw_stage.get("headers"), stage_name)
    out: dict[str, Any] = {
        "method": method,
        "url": clean_url,
        "headers": headers,
    }
    if stage_name in {"poll", "cancel"}:
        body_tpl = raw_stage.get("body_template")
        if body_tpl is not None and not isinstance(body_tpl, (dict, list, str)):
            raise ValueError(f"{stage_name}.body_template 必须为 JSON 对象、数组、字符串或 null")
        out["body_template"] = copy.deepcopy(body_tpl)
    return out


def validate_execution_config(
    config: dict[str, Any] | None,
    *,
    provider: Provider | None = None,
    allow_origins: set[tuple[str, str, int]] | None = None,
) -> dict[str, Any]:
    """
    Validate and normalize `ProviderModel.execution_config` synchronously (syntax, methods, bounds,
    placeholder restrictions, header hygiene, and same-origin pinning).
    """
    if config is None or config == {}:
        return {}
    if not isinstance(config, dict):
        raise ValueError("execution_config 必须是 JSON 对象")

    exec_mode = str(config.get("execution_mode") or "sync").strip().lower()
    if exec_mode not in VALID_EXECUTION_MODES:
        raise ValueError(f"execution_mode 仅支持 sync 或 async，收到：{exec_mode}")

    if exec_mode == "sync":
        return {"execution_mode": "sync"}

    preset_id = str(config.get("protocol_preset") or "").strip()
    if preset_id and preset_id not in ASYNC_PROTOCOL_PRESET_MAP:
        raise ValueError(f"未知的异步协议预设：{preset_id}")

    merged = merge_preset_execution_config(config)
    response_mode = str(merged.get("response_mode") or "normalized").strip().lower()
    if response_mode not in VALID_RESPONSE_MODES:
        raise ValueError(f"response_mode 仅支持 normalized 或 passthrough，收到：{response_mode}")

    wait_mode = str(merged.get("wait_mode") or "async_only").strip().lower()
    if wait_mode not in VALID_WAIT_MODES:
        raise ValueError(f"wait_mode 仅支持 async_only 或 sync_wait，收到：{wait_mode}")

    def _bound_int(key: str, default: int, lo: int, hi: int) -> int:
        raw_v = merged.get(key, default)
        try:
            iv = int(raw_v)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"{key} 必须为整数") from exc
        if iv < lo or iv > hi:
            raise ValueError(f"{key} 必须在 {lo} ~ {hi} 之间")
        return iv

    def _bound_float(key: str, default: float, lo: float, hi: float) -> float:
        raw_v = merged.get(key, default)
        try:
            fv = float(raw_v)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"{key} 必须为数值") from exc
        if not math.isfinite(fv) or fv < lo or fv > hi:
            raise ValueError(f"{key} 必须在 {lo} ~ {hi} 之间")
        return round(fv, 6)

    sync_wait_timeout_sec = _bound_int("sync_wait_timeout_sec", 30, 1, 60)
    poll_interval_sec = _bound_int("poll_interval_sec", 2, 1, 30)
    task_ttl_sec = _bound_int("task_ttl_sec", 86400, 60, 604800)
    min_async_reserve_cny = _bound_float("min_async_reserve_cny", 0.5, 0.0, 10000.0)
    omit_model_field = bool(merged.get("omit_model_field", False))

    submit_cfg = _validate_stage_config(
        merged.get("submit"),
        stage_name="submit",
        default_method="POST",
        allow_task_placeholders=False,
        provider=provider,
        allow_origins=allow_origins,
    )
    poll_cfg = _validate_stage_config(
        merged.get("poll"),
        stage_name="poll",
        default_method="GET",
        allow_task_placeholders=True,
        provider=provider,
        allow_origins=allow_origins,
    )
    cancel_cfg = _validate_stage_config(
        merged.get("cancel"),
        stage_name="cancel",
        default_method="POST",
        allow_task_placeholders=True,
        provider=provider,
        allow_origins=allow_origins,
    )
    content_cfg = _validate_stage_config(
        merged.get("content"),
        stage_name="content",
        default_method="GET",
        allow_task_placeholders=True,
        provider=provider,
        allow_origins=allow_origins,
    )

    extractors = merged.get("extractors")
    if extractors is not None and not isinstance(extractors, dict):
        raise ValueError("execution_config.extractors 必须是 JSON 对象")
    clean_extractors: dict[str, Any] = {}
    for k, v in (extractors or {}).items():
        ks = str(k or "").strip()
        if not ks:
            continue
        if isinstance(v, list):
            clean_extractors[ks] = [x for x in v if isinstance(x, (str, int, float, bool))]
        elif isinstance(v, (str, int, float, bool)):
            clean_extractors[ks] = [v]
        else:
            raise ValueError(f"extractors.{ks} 必须为路径字符串或路径数组")

    status_map = merged.get("status_map")
    if status_map is not None and not isinstance(status_map, dict):
        raise ValueError("execution_config.status_map 必须是 JSON 对象")
    clean_status_map: dict[str, str] = {}
    for k, v in (status_map or {}).items():
        ks = str(k or "").strip().lower()
        vs = str(v or "").strip().lower()
        if not ks:
            continue
        if vs not in CANONICAL_TASK_STATUSES:
            raise ValueError(
                f"status_map['{ks}'] 的目标状态 '{vs}' 无效，仅允许：{', '.join(sorted(CANONICAL_TASK_STATUSES))}"
            )
        clean_status_map[ks] = vs

    return {
        "execution_mode": "async",
        "protocol_preset": preset_id,
        "response_mode": response_mode,
        "wait_mode": wait_mode,
        "sync_wait_timeout_sec": sync_wait_timeout_sec,
        "poll_interval_sec": poll_interval_sec,
        "task_ttl_sec": task_ttl_sec,
        "min_async_reserve_cny": min_async_reserve_cny,
        "omit_model_field": omit_model_field,
        "submit": submit_cfg,
        "poll": poll_cfg,
        "cancel": cancel_cfg,
        "content": content_cfg,
        "extractors": clean_extractors,
        "status_map": clean_status_map,
    }


async def validate_execution_config_async(
    config: dict[str, Any] | None,
    *,
    provider: Provider | None = None,
    upstream_model: str = "",
    allow_origins: set[tuple[str, str, int]] | None = None,
) -> dict[str, Any]:
    """Full validation including async SSRF verification on resolved lifecycle URLs."""
    validated = validate_execution_config(config, provider=provider, allow_origins=allow_origins)
    if validated.get("execution_mode") != "async" or provider is None or provider.adapter_type == "mock":
        return validated
    adapter = provider_registry.get(provider.adapter_type)
    for stage in ("submit", "poll", "cancel", "content"):
        url_tpl = str((validated.get(stage) or {}).get("url") or "").strip()
        if not url_tpl:
            continue
        resolved = resolve_lifecycle_url(
            adapter,
            provider,
            url_tpl,
            "videos",
            upstream_model=upstream_model or "model-check",
            task_id="task-check",
            file_id="file-check",
            allow_task_placeholders=(stage != "submit"),
        )
        await validate_upstream_base_url_async(resolved, provider.adapter_type)
    return validated


def resolve_safe_dynamic_poll_url(
    dynamic_url: str | None,
    provider: Provider,
) -> str | None:
    """
    Validate an upstream-returned dynamic `poll_url` against syntax + same-origin pinning.
    Returns normalized absolute URL if safe and same-origin; returns None if blank;
    raises ValueError if cross-origin or syntactically unsafe.
    """
    raw = (dynamic_url or "").strip()
    if not raw:
        return None
    clean = validate_endpoint_override(raw, capability="videos", allow_task_placeholders=False)
    if not clean.lower().startswith(("http://", "https://")):
        # Relative path on same origin is resolved via provider base_url
        adapter = provider_registry.get(provider.adapter_type)
        return resolve_lifecycle_url(adapter, provider, clean, "videos", allow_task_placeholders=False)
    if not is_origin_allowed_for_provider(clean, provider):
        raise ValueError("安全策略拦截：上游返回的动态 poll_url 与供应商不在同一域名来源，已拒绝跟随")
    return clean


def extract_async_fields(
    response_json: dict[str, Any] | None,
    config: dict[str, Any] | None,
    request_json: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """
    Declaratively extract async lifecycle fields (`task_id`, `status`, `progress`, `video_url`,
    `file_id`, `error_message`, `poll_url`, `duration_sec`, `resolution`, `video_tokens`, ...)
    using `app.core.billing_rules.resolve_dotted_path`.
    """
    merged_cfg = merge_preset_execution_config(config)
    extractors = merged_cfg.get("extractors") or DEFAULT_EXTRACTORS
    custom_smap = merged_cfg.get("status_map") or {}
    combined_smap = {**DEFAULT_STATUS_MAP, **{str(k).lower(): str(v).lower() for k, v in custom_smap.items()}}

    sources = {
        "response": response_json if isinstance(response_json, dict) else {},
        "request": request_json if isinstance(request_json, dict) else {},
    }

    extracted: dict[str, Any] = {}
    matched_paths: dict[str, str] = {}
    for field_name, spec in extractors.items():
        candidates = spec if isinstance(spec, list) else [spec]
        val: Any = None
        matched = ""
        for item in candidates:
            if isinstance(item, str):
                s = item.strip()
                if s.startswith(("response.", "request.")):
                    res = resolve_dotted_path(sources, s)
                    if res is not None and res != "":
                        val = res
                        matched = s
                        break
                elif s:
                    val = s
                    matched = "default"
                    break
            elif item is not None:
                val = item
                matched = "default"
                break
        if val is not None:
            extracted[field_name] = val
            matched_paths[field_name] = matched

    raw_status = str(extracted.get("status") or "").strip().lower()
    canonical_status = combined_smap.get(raw_status, "")
    if not canonical_status and raw_status in CANONICAL_TASK_STATUSES:
        canonical_status = raw_status
    if not canonical_status:
        # Infer from presence of video_url or error_message if status missing
        if extracted.get("video_url"):
            canonical_status = "succeeded"
        elif extracted.get("error_message") and not extracted.get("task_id"):
            canonical_status = "failed"
        else:
            canonical_status = "queued"

    progress_val = 0
    if extracted.get("progress") is not None:
        try:
            progress_val = max(0, min(100, int(float(extracted["progress"]))))
        except (TypeError, ValueError):
            progress_val = 0
    if canonical_status == "succeeded" and progress_val == 0:
        progress_val = 100

    task_id_val = str(extracted.get("task_id") or "").strip()
    return {
        "task_id": task_id_val,
        "raw_status": raw_status,
        "status": canonical_status,
        "progress": progress_val,
        "video_url": str(extracted.get("video_url") or "").strip(),
        "file_id": str(extracted.get("file_id") or "").strip(),
        "error_message": str(extracted.get("error_message") or "").strip(),
        "poll_url": str(extracted.get("poll_url") or "").strip(),
        "duration_sec": extracted.get("duration_sec"),
        "resolution": str(extracted.get("resolution") or "").strip().lower(),
        "video_tokens": extracted.get("video_tokens"),
        "all_fields": extracted,
        "matched_paths": matched_paths,
    }


def _strip_response_path_segments(expr: str) -> list[str] | None:
    raw = str(expr or "").strip()
    if not raw:
        return None
    path_only = raw.split("|", 1)[0].strip()
    if path_only.startswith("response."):
        path_only = path_only[len("response.") :]
    elif path_only.startswith("request."):
        return None
    segs = [seg.strip() for seg in path_only.split(".") if seg.strip()]
    return segs or None


def rewrite_task_id_in_payload(
    payload: Any,
    new_task_id: str,
    task_id_paths: list[str] | None = None,
) -> Any:
    """
    Deep-copy upstream JSON payload and replace the first matched `task_id` dotted path in-place
    with the gateway `og_task_xxx` identifier for `response_mode="passthrough"`.
    """
    out = copy.deepcopy(payload)
    if not isinstance(out, dict):
        return out
    paths = task_id_paths if task_id_paths else list(DEFAULT_EXTRACTORS["task_id"])
    for expr in paths:
        segs = _strip_response_path_segments(str(expr))
        if not segs:
            continue
        cur: Any = out
        ok = True
        for seg in segs[:-1]:
            if isinstance(cur, dict) and seg in cur:
                cur = cur[seg]
            elif isinstance(cur, list):
                try:
                    cur = cur[int(seg)]
                except (ValueError, IndexError):
                    ok = False
                    break
            else:
                ok = False
                break
        if not ok:
            continue
        leaf = segs[-1]
        if isinstance(cur, dict) and leaf in cur and cur[leaf] not in (None, ""):
            cur[leaf] = new_task_id
            return out
        if isinstance(cur, list):
            try:
                idx = int(leaf)
                if cur[idx] not in (None, ""):
                    cur[idx] = new_task_id
                    return out
            except (ValueError, IndexError):
                pass
    out["task_id"] = new_task_id
    return out


def render_body_template(template: Any, context_vars: dict[str, Any]) -> Any:
    """
    Recursively substitute `{task_id}`, `{model}`, `{file_id}` placeholders inside JSON dict/list/str templates
    for POST poll/cancel upstream APIs.
    """
    if template is None:
        return None
    if isinstance(template, str):
        rendered = template
        for k, v in context_vars.items():
            placeholder = "{" + str(k) + "}"
            if placeholder in rendered:
                rendered = rendered.replace(placeholder, str(v if v is not None else ""))
        return rendered
    if isinstance(template, list):
        return [render_body_template(item, context_vars) for item in template]
    if isinstance(template, dict):
        return {str(k): render_body_template(v, context_vars) for k, v in template.items()}
    return template
