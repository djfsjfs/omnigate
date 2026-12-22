from __future__ import annotations

import base64
import hashlib
import hmac
import ipaddress
import json
import os
import time
from collections import deque
from typing import Any
from urllib.parse import urlparse

from fastapi import Depends, Header, HTTPException, Request

from app.config import settings

try:
    from cryptography.fernet import Fernet, InvalidToken

    _HAS_FERNET = True
except ImportError:
    Fernet = None  # type: ignore[assignment]
    InvalidToken = Exception  # type: ignore[assignment,misc]
    _HAS_FERNET = False

_FERNET_PREFIX = "enc:f1:"
_FALLBACK_PREFIX = "enc:v1:"


def _derive_bytes(purpose: str) -> bytes:
    raw = f"{settings.omnigate_secret_key}:{purpose}".encode("utf-8")
    return hashlib.sha256(raw).digest()


def _get_fernet() -> Any:
    key = base64.urlsafe_b64encode(_derive_bytes("fernet-key"))
    return Fernet(key)


def _xor_keystream(data: bytes, nonce: bytes, enc_key: bytes) -> bytes:
    out = bytearray(len(data))
    counter = 0
    offset = 0
    while offset < len(data):
        block = hashlib.sha256(enc_key + nonce + counter.to_bytes(4, "big")).digest()
        chunk = data[offset : offset + len(block)]
        for i, b in enumerate(chunk):
            out[offset + i] = b ^ block[i]
        offset += len(chunk)
        counter += 1
    return bytes(out)


def is_encrypted_secret(value: str | None) -> bool:
    s = (value or "").strip()
    return s.startswith(_FERNET_PREFIX) or s.startswith(_FALLBACK_PREFIX)


def encrypt_secret(plaintext: str | None) -> str:
    """
    加密上游供应商 API Key 落库存储。
    - 优先使用 cryptography.fernet (AES-128-CBC + HMAC-SHA256)
    - 缺失依赖时自动降级为标准库 SHA256-CTR + HMAC-SHA256 认证加密
    - 空字符串或已加密串保持幂等
    """
    s = (plaintext or "").strip()
    if not s or is_encrypted_secret(s):
        return s

    if _HAS_FERNET:
        token = _get_fernet().encrypt(s.encode("utf-8")).decode("ascii")
        return f"{_FERNET_PREFIX}{token}"

    nonce = os.urandom(16)
    enc_key = _derive_bytes("fallback-enc")
    mac_key = _derive_bytes("fallback-mac")
    ct = _xor_keystream(s.encode("utf-8"), nonce, enc_key)
    tag = hmac.new(mac_key, nonce + ct, hashlib.sha256).digest()[:16]
    packed = base64.urlsafe_b64encode(nonce + tag + ct).decode("ascii")
    return f"{_FALLBACK_PREFIX}{packed}"


def decrypt_secret(stored: str | None) -> str:
    """
    透明解密 API Key；兼容历史明文记录，确保已有 SQLite 数据零破坏平滑迁移。
    """
    s = (stored or "").strip()
    if not s:
        return ""
    if s.startswith(_FERNET_PREFIX):
        if not _HAS_FERNET:
            return ""
        raw_token = s[len(_FERNET_PREFIX) :].encode("ascii")
        try:
            return _get_fernet().decrypt(raw_token).decode("utf-8")
        except InvalidToken:
            return ""
    if s.startswith(_FALLBACK_PREFIX):
        try:
            blob = base64.urlsafe_b64decode(s[len(_FALLBACK_PREFIX) :].encode("ascii"))
            nonce, tag, ct = blob[:16], blob[16:32], blob[32:]
            enc_key = _derive_bytes("fallback-enc")
            mac_key = _derive_bytes("fallback-mac")
            expected = hmac.new(mac_key, nonce + ct, hashlib.sha256).digest()[:16]
            if not hmac.compare_digest(tag, expected):
                return ""
            return _xor_keystream(ct, nonce, enc_key).decode("utf-8")
        except Exception:
            return ""
    return s


# ==================== Lightweight HS256 JWT ====================


def _b64url_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64url_decode(data: str) -> bytes:
    pad = "=" * (-len(data) % 4)
    return base64.urlsafe_b64decode((data + pad).encode("ascii"))


def hash_password(password: str) -> str:
    salt = os.urandom(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, 100_000)
    return f"pbkdf2:sha256:{base64.urlsafe_b64encode(salt).decode('ascii')}:{base64.urlsafe_b64encode(dk).decode('ascii')}"


def verify_password(password: str, stored_hash: str) -> bool:
    try:
        scheme, algo, salt_b64, dk_b64 = stored_hash.split(":", 3)
        if scheme != "pbkdf2" or algo != "sha256":
            return False
        salt = base64.urlsafe_b64decode(salt_b64.encode("ascii"))
        expected = base64.urlsafe_b64decode(dk_b64.encode("ascii"))
        actual = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, 100_000)
        return hmac.compare_digest(actual, expected)
    except Exception:
        return False


def create_admin_token(username: str, role: str = "super_admin") -> tuple[str, int]:
    now = int(time.time())
    expires_in = max(300, int(settings.omnigate_jwt_expire_hours) * 3600)
    header = {"alg": "HS256", "typ": "JWT"}
    payload = {
        "sub": username,
        "role": role,
        "iat": now,
        "exp": now + expires_in,
    }
    h_b64 = _b64url_encode(json.dumps(header, separators=(",", ":")).encode("utf-8"))
    p_b64 = _b64url_encode(json.dumps(payload, separators=(",", ":")).encode("utf-8"))
    signing_input = f"{h_b64}.{p_b64}".encode("ascii")
    sig = hmac.new(_derive_bytes("jwt-hs256"), signing_input, hashlib.sha256).digest()
    return f"{h_b64}.{p_b64}.{_b64url_encode(sig)}", expires_in


def verify_admin_token(token: str) -> dict[str, Any]:
    try:
        parts = token.strip().split(".")
        if len(parts) != 3:
            raise ValueError("invalid token format")
        h_b64, p_b64, s_b64 = parts
        signing_input = f"{h_b64}.{p_b64}".encode("ascii")
        expected_sig = hmac.new(_derive_bytes("jwt-hs256"), signing_input, hashlib.sha256).digest()
        actual_sig = _b64url_decode(s_b64)
        if not hmac.compare_digest(expected_sig, actual_sig):
            raise ValueError("invalid signature")
        payload = json.loads(_b64url_decode(p_b64).decode("utf-8"))
        if int(payload.get("exp", 0)) < int(time.time()):
            raise ValueError("token expired")
        return payload
    except Exception as exc:
        raise HTTPException(status_code=401, detail="管理员登录已失效，请重新登录") from exc


def verify_admin_credentials(username: str, password: str) -> bool:
    u_ok = hmac.compare_digest(username.strip(), settings.omnigate_admin_user)
    p_ok = hmac.compare_digest(password, settings.omnigate_admin_password)
    return u_ok and p_ok


async def require_admin_auth(
    request: Request,
    authorization: str | None = Header(default=None),
) -> dict[str, Any]:
    if not settings.omnigate_admin_auth_enabled:
        return {"sub": settings.omnigate_admin_user, "role": "super_admin", "auth_enabled": False}
    if not authorization or not authorization.lower().startswith("bearer "):
        raise HTTPException(status_code=401, detail="需要管理员登录后才能访问控制台接口")
    token = authorization[7:].strip()
    payload = verify_admin_token(token)
    role = str(payload.get("role") or "super_admin")
    if role == "auditor" and request.method.upper() not in {"GET", "HEAD", "OPTIONS"}:
        raise HTTPException(status_code=403, detail="权限不足：只读审计员角色仅允许查看与导出，无法修改配置")
    return payload


async def require_super_admin(user: dict[str, Any] = Depends(require_admin_auth)) -> dict[str, Any]:
    if settings.omnigate_admin_auth_enabled and str(user.get("role") or "") not in {"super_admin", "admin"}:
        raise HTTPException(status_code=403, detail="权限不足：该操作仅限超级管理员执行")
    return user


# ==================== App Key Masking & Hashing ====================


def mask_app_key(raw: str | None) -> str:
    s = (raw or "").strip()
    if not s or s == "anonymous":
        return s or "anonymous"
    if "••••" in s:
        return s
    if len(s) <= 10:
        return "sk-••••"
    prefix = s[:8] if s.startswith("sk-omni-") else s[:4]
    return f"{prefix}••••{s[-4:]}"


def hash_app_key(raw: str) -> str:
    return hashlib.sha256(raw.strip().encode("utf-8")).hexdigest()


# ==================== Login Brute-Force Rate Limiter ====================


class LoginRateLimiter:
    """登录接口防暴力破解滑动窗口限流器"""

    def __init__(self, max_attempts: int = 5, window_seconds: int = 300) -> None:
        self.max_attempts = max_attempts
        self.window_seconds = window_seconds
        self._failures: dict[str, deque[float]] = {}

    def _prune(self, key: str, now: float) -> deque[float]:
        dq = self._failures.setdefault(key, deque())
        while dq and now - dq[0] > self.window_seconds:
            dq.popleft()
        return dq

    def check_allowed(self, key: str) -> tuple[bool, int]:
        now = time.monotonic()
        dq = self._prune(key, now)
        if len(dq) >= self.max_attempts:
            retry_after = max(1, int(self.window_seconds - (now - dq[0])))
            return False, retry_after
        return True, 0

    def record_failure(self, key: str) -> None:
        now = time.monotonic()
        dq = self._prune(key, now)
        dq.append(now)

    def clear(self, key: str) -> None:
        self._failures.pop(key, None)

    def reset_all(self) -> None:
        self._failures.clear()


login_rate_limiter = LoginRateLimiter()


# ==================== Upstream SSRF Guard ====================

_BLOCKED_METADATA_HOSTS = {
    "169.254.169.254",
    "metadata.google.internal",
    "metadata.goog",
    "metadata.aliyuncs.com",
    "100.100.100.200",
}


def validate_upstream_base_url(url: str, adapter_type: str = "custom_openai") -> str:
    """
    校验上游供应商 Base URL，防止 SSRF 探测云厂商元数据地址或非法协议。
    本地 Ollama 允许 loopback 地址；常规供应商禁止 link-local/metadata/0.0.0.0。
    """
    cleaned = (url or "").strip()
    if adapter_type == "mock":
        return cleaned
    if not cleaned:
        return cleaned

    parsed = urlparse(cleaned)
    if parsed.scheme not in {"http", "https"}:
        raise HTTPException(status_code=400, detail="供应商 Base URL 仅支持 http 或 https 协议")

    host = (parsed.hostname or "").strip().lower()
    if not host:
        raise HTTPException(status_code=400, detail="供应商 Base URL 缺少有效主机名")

    if host in _BLOCKED_METADATA_HOSTS:
        raise HTTPException(status_code=400, detail=f"安全策略拦截：禁止将云元数据地址 ({host}) 配置为上游供应商")

    if settings.omnigate_allow_private_upstream_urls:
        return cleaned

    try:
        ip = ipaddress.ip_address(host)
        if ip.is_link_local or ip.is_unspecified or ip.is_multicast:
            raise HTTPException(status_code=400, detail=f"安全策略拦截：禁止将链路本地或保留地址 ({host}) 配置为上游供应商")
        if ip.is_loopback and adapter_type != "ollama":
            raise HTTPException(
                status_code=400,
                detail="安全策略拦截：仅本地 Ollama 适配器默认允许 loopback 地址（如需放开请设置 OMNIGATE_ALLOW_PRIVATE_UPSTREAM_URLS=true）",
            )
    except ValueError:
        # Hostname (not literal IP)
        if host == "localhost" and adapter_type != "ollama":
            raise HTTPException(
                status_code=400,
                detail="安全策略拦截：仅本地 Ollama 适配器默认允许 localhost（如需放开请设置 OMNIGATE_ALLOW_PRIVATE_UPSTREAM_URLS=true）",
            )

    return cleaned
