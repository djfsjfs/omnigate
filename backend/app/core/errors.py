from __future__ import annotations

from typing import Any

from fastapi.responses import JSONResponse


def resolve_openai_error_type(status_code: int, code: str = "") -> str:
    """将状态码与业务错误码映射为 OpenAI SDK / 智能体框架可标准识别的 error.type"""
    c = (code or "").lower()
    if status_code == 400 or status_code == 422 or "invalid_request" in c:
        return "invalid_request_error"
    if status_code == 401 or "api_key" in c or ("key" in c and "auth" in c):
        return "authentication_error"
    if status_code == 402 or "budget" in c or "quota" in c:
        return "insufficient_quota"
    if status_code == 403 or "forbidden" in c or "injection" in c or "not_allowed" in c:
        return "permission_error"
    if status_code == 404 or "not_found" in c:
        return "not_found_error"
    if status_code == 429 or "rate_limit" in c or "rpm" in c or "tpm" in c:
        return "rate_limit_error"
    if status_code in {408, 502, 504}:
        return "upstream_error"
    if status_code == 503:
        return "service_unavailable_error"
    return "server_error"


def is_retryable_status(status_code: int) -> bool:
    return status_code in {408, 429, 500, 502, 503, 504}


def build_error_payload(
    *,
    status_code: int,
    code: str,
    message: str,
    param: str | None = None,
    request_id: str | None = None,
    source: str = "gateway",
    retry_after: int | None = None,
) -> dict[str, Any]:
    err: dict[str, Any] = {
        "message": message,
        "type": resolve_openai_error_type(status_code, code),
        "code": code,
        "param": param,
        "source": source,
        "retryable": is_retryable_status(status_code),
    }
    if request_id:
        err["request_id"] = request_id
    if retry_after is not None:
        err["retry_after"] = retry_after
    return {"error": err}


def build_openai_error_response(
    *,
    status_code: int,
    code: str,
    message: str,
    param: str | None = None,
    request_id: str | None = None,
    source: str = "gateway",
    retry_after: int | None = None,
    extra_headers: dict[str, str] | None = None,
) -> JSONResponse:
    headers: dict[str, str] = {}
    if extra_headers:
        headers.update({str(k): str(v) for k, v in extra_headers.items()})
    if request_id:
        headers["X-OmniGate-Request-Id"] = request_id
    if retry_after is not None:
        headers["Retry-After"] = str(retry_after)
    return JSONResponse(
        status_code=status_code,
        content=build_error_payload(
            status_code=status_code,
            code=code,
            message=message,
            param=param,
            request_id=request_id,
            source=source,
            retry_after=retry_after,
        ),
        headers=headers,
    )
