from __future__ import annotations

import base64
from dataclasses import dataclass, field
import hashlib
import hmac
import ipaddress
import json
import os
import secrets
import time
from collections import deque
from typing import Any
from urllib.parse import urlparse

from fastapi import Depends, Header, HTTPException, Request
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.core.rbac import (
    ALL_PERMISSION_CODES,
    PERMISSION_LABEL_MAP,
    build_user_sidebar_tree,
    expand_permissions,
)
from app.db.database import get_db
from app.db.models import AdminAuditLog, AdminUser, MenuItem, Role, VirtualKey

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


_REVOKED_JTIS: dict[str, int] = {}  # jti -> exp_ts
_MAX_REVOKED_JTIS = 10_000


def _prune_revoked_jtis(now: int) -> None:
    expired = [k for k, exp in _REVOKED_JTIS.items() if exp < now]
    for k in expired:
        _REVOKED_JTIS.pop(k, None)
    if len(_REVOKED_JTIS) >= _MAX_REVOKED_JTIS:
        # Evict earliest-expiring entries to guarantee bounded memory
        overflow = len(_REVOKED_JTIS) - _MAX_REVOKED_JTIS + 1
        for k, _ in sorted(_REVOKED_JTIS.items(), key=lambda kv: kv[1])[:overflow]:
            _REVOKED_JTIS.pop(k, None)


def revoke_admin_token(token: str) -> bool:
    """Revoke a valid admin JWT by recording its jti until expiry."""
    try:
        payload = verify_admin_token(token)
    except HTTPException:
        return False
    jti = str(payload.get("jti") or "").strip()
    exp = int(payload.get("exp") or (int(time.time()) + 3600))
    if jti:
        _prune_revoked_jtis(int(time.time()))
        _REVOKED_JTIS[jti] = exp
        return True
    return False


def create_admin_token(username: str, role: str = "super_admin") -> tuple[str, int]:
    now = int(time.time())
    expires_in = max(300, int(settings.omnigate_jwt_expire_hours) * 3600)
    header = {"alg": "HS256", "typ": "JWT"}
    payload = {
        "sub": username,
        "role": role,
        "jti": secrets.token_hex(12),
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
        now = int(time.time())
        if int(payload.get("exp", 0)) < now:
            raise ValueError("token expired")
        jti = str(payload.get("jti") or "")
        if jti and jti in _REVOKED_JTIS:
            if _REVOKED_JTIS[jti] >= now:
                raise ValueError("token revoked")
            _REVOKED_JTIS.pop(jti, None)
        return payload
    except Exception as exc:
        raise HTTPException(status_code=401, detail="管理员登录已失效，请重新登录") from exc


def verify_admin_credentials(username: str, password: str) -> bool:
    u_ok = hmac.compare_digest(username.strip(), settings.omnigate_admin_user)
    p_ok = hmac.compare_digest(password, settings.omnigate_admin_password)
    return u_ok and p_ok


@dataclass
class AuthPrincipal:
    user_id: int | None
    username: str
    display_name: str
    role_code: str
    role_name: str
    data_scope: str  # "all" | "own"
    permissions: list[str] = field(default_factory=list)
    allowed_app_ids: list[int] = field(default_factory=list)
    menus: list[dict[str, Any]] = field(default_factory=list)
    is_super_admin: bool = False
    is_env_root: bool = False

    def has_perm(self, perm: str) -> bool:
        if self.is_super_admin or "*" in self.permissions:
            return True
        return perm in self.permissions

    def can_access_app(self, vk: VirtualKey) -> bool:
        if self.is_super_admin or self.data_scope == "all":
            return True
        if self.user_id is not None and vk.owner_user_id == self.user_id:
            return True
        return vk.id in self.allowed_app_ids

    def to_dict(self) -> dict[str, Any]:
        return {
            "user_id": self.user_id,
            "user": self.username,
            "display_name": self.display_name or self.username,
            "role": self.role_code,
            "role_name": self.role_name,
            "data_scope": self.data_scope,
            "permissions": self.permissions,
            "allowed_app_ids": self.allowed_app_ids,
            "menus": self.menus,
            "is_super_admin": self.is_super_admin,
            "is_env_root": self.is_env_root,
        }


async def get_all_menus_and_perm_codes(db: AsyncSession) -> tuple[list[MenuItem], set[str]]:
    menu_rows = list((await db.execute(select(MenuItem).order_by(MenuItem.sort_order, MenuItem.id))).scalars().all())
    extra_codes = {m.perm_code.strip() for m in menu_rows if m.perm_code and m.perm_code.strip()}
    return menu_rows, extra_codes


async def resolve_principal_from_username(
    username: str,
    fallback_role: str,
    db: AsyncSession,
    *,
    is_env_root: bool = False,
) -> AuthPrincipal:
    db_user = (await db.execute(select(AdminUser).where(AdminUser.username == username))).scalar_one_or_none()
    role_code = db_user.role if db_user is not None else fallback_role
    display_name = (db_user.display_name or db_user.username) if db_user is not None else username
    user_id = db_user.id if db_user is not None else None

    if db_user is not None and not db_user.active:
        raise HTTPException(status_code=403, detail="当前账号已被停用，请联系超级管理员")

    allowed_app_ids: list[int] = []
    if db_user is not None:
        try:
            raw_ids = json.loads(db_user.allowed_app_ids_json or "[]")
            if isinstance(raw_ids, list):
                allowed_app_ids = [int(x) for x in raw_ids if str(x).isdigit()]
        except Exception:
            allowed_app_ids = []

    menu_rows, extra_codes = await get_all_menus_and_perm_codes(db)
    role_row = (await db.execute(select(Role).where(Role.code == role_code))).scalar_one_or_none()
    if role_code in {"super_admin", "admin"}:
        all_perms = expand_permissions(["*"], extra_codes)
        return AuthPrincipal(
            user_id=user_id,
            username=username,
            display_name=display_name,
            role_code="super_admin",
            role_name=role_row.name if role_row else "超级管理员",
            data_scope="all",
            permissions=all_perms,
            allowed_app_ids=allowed_app_ids,
            menus=build_user_sidebar_tree(menu_rows, all_perms, is_super_admin=True),
            is_super_admin=True,
            is_env_root=is_env_root and db_user is None,
        )

    if role_row is not None:
        try:
            raw_perms = json.loads(role_row.permissions_json or "[]")
        except Exception:
            raw_perms = []
        raw_list = raw_perms if isinstance(raw_perms, list) else []
        perms = expand_permissions(raw_list, extra_codes)
        is_super = "*" in raw_list
        return AuthPrincipal(
            user_id=user_id,
            username=username,
            display_name=display_name,
            role_code=role_row.code,
            role_name=role_row.name,
            data_scope=role_row.data_scope or "all",
            permissions=perms,
            allowed_app_ids=allowed_app_ids,
            menus=build_user_sidebar_tree(menu_rows, perms, is_super_admin=is_super),
            is_super_admin=is_super,
            is_env_root=False,
        )

    return AuthPrincipal(
        user_id=user_id,
        username=username,
        display_name=display_name,
        role_code=role_code,
        role_name=role_code,
        data_scope="own",
        permissions=[],
        allowed_app_ids=allowed_app_ids,
        menus=build_user_sidebar_tree(menu_rows, [], is_super_admin=False),
        is_super_admin=False,
        is_env_root=False,
    )


async def get_current_principal(
    request: Request,
    authorization: str | None = Header(default=None),
    db: AsyncSession = Depends(get_db),
) -> AuthPrincipal:
    if not settings.omnigate_admin_auth_enabled:
        menu_rows, extra_codes = await get_all_menus_and_perm_codes(db)
        all_perms = expand_permissions(["*"], extra_codes)
        return AuthPrincipal(
            user_id=None,
            username=settings.omnigate_admin_user,
            display_name=settings.omnigate_admin_user,
            role_code="super_admin",
            role_name="超级管理员",
            data_scope="all",
            permissions=all_perms,
            allowed_app_ids=[],
            menus=build_user_sidebar_tree(menu_rows, all_perms, is_super_admin=True),
            is_super_admin=True,
            is_env_root=True,
        )
    if not authorization or not authorization.lower().startswith("bearer "):
        raise HTTPException(status_code=401, detail="需要管理员登录后才能访问控制台接口")
    token = authorization[7:].strip()
    payload = verify_admin_token(token)
    username = str(payload.get("sub") or "")
    token_role = str(payload.get("role") or "super_admin")
    is_env_root = username == settings.omnigate_admin_user
    principal = await resolve_principal_from_username(username, token_role, db, is_env_root=is_env_root)
    request.state.principal = principal
    return principal


async def require_admin_auth(
    principal: AuthPrincipal = Depends(get_current_principal),
) -> AuthPrincipal:
    return principal


def require_perm(perm: str):
    async def _dep(principal: AuthPrincipal = Depends(get_current_principal)) -> AuthPrincipal:
        if not principal.has_perm(perm):
            label = PERMISSION_LABEL_MAP.get(perm, perm)
            raise HTTPException(
                status_code=403,
                detail=f"权限不足：角色「{principal.role_name}」缺少「{label}」({perm}) 权限",
            )
        return principal

    return _dep


async def require_super_admin(principal: AuthPrincipal = Depends(get_current_principal)) -> AuthPrincipal:
    if settings.omnigate_admin_auth_enabled and not principal.is_super_admin:
        raise HTTPException(status_code=403, detail="权限不足：该操作仅限超级管理员执行")
    return principal


async def record_admin_audit(
    db: AsyncSession,
    principal: AuthPrincipal | None,
    *,
    action: str,
    resource_type: str,
    resource_name: str = "",
    detail: str = "",
    request: Request | None = None,
) -> None:
    actor = principal.username if principal else "system"
    role = principal.role_code if principal else "system"
    ip = request.client.host if (request and request.client) else ""
    db.add(
        AdminAuditLog(
            actor_username=actor,
            actor_role=role,
            action=action,
            resource_type=resource_type,
            resource_name=resource_name[:160],
            detail=detail[:512],
            client_ip=ip[:64],
        )
    )
    await db.commit()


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
        if len(self._failures) > 1000:
            stale_keys = [
                k for k, q in list(self._failures.items()) if not q or now - q[-1] > self.window_seconds
            ]
            for sk in stale_keys:
                self._failures.pop(sk, None)
        dq = self._failures.get(key)
        if dq is None:
            return deque()
        while dq and now - dq[0] > self.window_seconds:
            dq.popleft()
        if not dq:
            self._failures.pop(key, None)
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
        self._failures[key] = dq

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
