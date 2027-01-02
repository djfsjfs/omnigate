from __future__ import annotations

import asyncio
import base64
from dataclasses import dataclass, field
import hashlib
import hmac
import ipaddress
import json
import os
import secrets
import struct
import time
from collections import deque
from typing import Any
from urllib.parse import quote, urlparse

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
            if len(blob) < 32:
                return ""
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


async def revoke_admin_token_async(token: str) -> bool:
    """Revoke an admin JWT locally and across all cluster nodes when distributed."""
    try:
        payload = verify_admin_token(token)
    except HTTPException:
        return False
    jti = str(payload.get("jti") or "").strip()
    now = int(time.time())
    exp = int(payload.get("exp") or (now + 3600))
    if not jti:
        return False
    _prune_revoked_jtis(now)
    _REVOKED_JTIS[jti] = exp
    from app.core.cluster import cluster_manager

    if cluster_manager.is_distributed:
        await cluster_manager.set_flag(f"jwt_revoked:{jti}", ttl_seconds=max(10, exp - now))
    return True


def create_admin_token(username: str, role: str = "super_admin", token_version: int = 1) -> tuple[str, int]:
    now = int(time.time())
    expires_in = max(300, int(settings.omnigate_jwt_expire_hours) * 3600)
    header = {"alg": "HS256", "typ": "JWT"}
    payload = {
        "sub": username,
        "role": role,
        "tv": int(token_version or 1),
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
        header = json.loads(_b64url_decode(h_b64).decode("utf-8"))
        if not isinstance(header, dict) or header.get("alg") != "HS256":
            raise ValueError("unsupported jwt alg")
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
    totp_enabled: bool = False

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
            "totp_enabled": self.totp_enabled,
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
    token_version: int | None = None,
    require_token_version: bool = False,
) -> AuthPrincipal:
    if not username:
        raise HTTPException(status_code=401, detail="无效的管理员登录凭证")
    db_user = (await db.execute(select(AdminUser).where(AdminUser.username == username))).scalar_one_or_none()
    if db_user is None and not is_env_root:
        raise HTTPException(status_code=401, detail="账号不存在或已被删除，请重新登录")
    if db_user is not None:
        current_tv = int(getattr(db_user, "token_version", 1) or 1)
        if token_version is not None:
            try:
                claimed_tv = int(token_version)
            except (TypeError, ValueError):
                claimed_tv = -1
            if claimed_tv != current_tv:
                raise HTTPException(status_code=401, detail="登录凭证已失效（密码、角色或 MFA 安全设置已变更），请重新登录")
        elif require_token_version and current_tv > 1:
            raise HTTPException(status_code=401, detail="旧版登录凭证已失效（账号安全状态已变更），请重新登录")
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
    has_totp = bool(db_user is not None and getattr(db_user, "totp_enabled", False) and (getattr(db_user, "totp_secret_enc", "") or "").strip())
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
            totp_enabled=has_totp,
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
            totp_enabled=has_totp,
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
        totp_enabled=has_totp,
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
    jti = str(payload.get("jti") or "").strip()
    if jti:
        from app.core.cluster import cluster_manager

        if cluster_manager.is_distributed and await cluster_manager.has_flag(f"jwt_revoked:{jti}"):
            raise HTTPException(status_code=401, detail="管理员登录已失效，请重新登录")
    username = str(payload.get("sub") or "")
    token_role = str(payload.get("role") or "")
    is_env_root = bool(username) and username == settings.omnigate_admin_user
    if is_env_root and not token_role:
        token_role = "super_admin"
    raw_tv = payload.get("tv")
    principal = await resolve_principal_from_username(
        username,
        token_role,
        db,
        is_env_root=is_env_root,
        token_version=raw_tv if raw_tv is not None else None,
        require_token_version=True,
    )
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
    client_ip: str = "",
) -> None:
    actor = principal.username if principal else "system"
    role = principal.role_code if principal else "system"
    ip = client_ip or (extract_client_ip(request) if request is not None else "")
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


def is_hashed_app_key(value: str | None) -> bool:
    return bool(value and value.startswith("sha256:") and len(value) == 71)


def make_stored_app_key(plain: str) -> tuple[str, str, str]:
    """Return (stored_key_value, key_hash, key_masked) so plaintext App Keys are never stored at rest."""
    raw = (plain or "").strip()
    if is_hashed_app_key(raw):
        h = raw.split(":", 1)[1]
        return raw, h, f"sk-omni-••••{h[-4:]}"
    h = hash_app_key(raw)
    return f"sha256:{h}", h, mask_app_key(raw)


def _ip_matches_trusted(ip_str: str, trusted_spec: str) -> bool:
    entries = [e.strip() for e in (trusted_spec or "").split(",") if e.strip()]
    if not entries:
        return False
    if "*" in entries:
        return True
    try:
        addr = ipaddress.ip_address(ip_str.strip())
    except ValueError:
        return False
    for entry in entries:
        try:
            if "/" in entry:
                if addr in ipaddress.ip_network(entry, strict=False):
                    return True
            elif addr == ipaddress.ip_address(entry):
                return True
        except ValueError:
            continue
    return False


def extract_client_ip(request: Request) -> str:
    """
    Extract client IP safely. Only honors X-Forwarded-For when the direct peer
    (request.client.host) belongs to OMNIGATE_TRUSTED_PROXIES, picking the
    rightmost untrusted hop to prevent header spoofing.
    """
    peer = (request.client.host if request.client else "") or ""
    trusted_spec = settings.omnigate_trusted_proxies
    if peer and _ip_matches_trusted(peer, trusted_spec):
        xff = (request.headers.get("x-forwarded-for") or "").strip()
        if xff:
            hops = [h.strip() for h in xff.split(",") if h.strip()]
            for hop in reversed(hops):
                if not _ip_matches_trusted(hop, trusted_spec):
                    return hop
            if hops:
                return hops[0]
    return peer


# ==================== RFC 6238 TOTP MFA (Zero External Deps) ====================


def generate_totp_secret(n_bytes: int = 20) -> str:
    """Generate a Base32-encoded 160-bit TOTP secret compatible with Google/Microsoft Authenticator."""
    return base64.b32encode(os.urandom(n_bytes)).decode("ascii").rstrip("=")


def _normalize_b32_secret(secret: str) -> bytes:
    cleaned = secret.strip().replace(" ", "").upper()
    pad = "=" * (-len(cleaned) % 8)
    return base64.b32decode((cleaned + pad).encode("ascii"), casefold=True)


def generate_totp_code(secret: str, *, for_time: int | None = None, step: int = 30, digits: int = 6) -> str:
    key = _normalize_b32_secret(secret)
    ts = int(time.time()) if for_time is None else int(for_time)
    counter = ts // step
    msg = struct.pack(">Q", counter)
    digest = hmac.new(key, msg, hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    code_int = (struct.unpack(">I", digest[offset : offset + 4])[0] & 0x7FFFFFFF) % (10**digits)
    return f"{code_int:0{digits}d}"


_TOTP_LAST_STEP: dict[str, int] = {}
_MAX_TOTP_TRACKED = 10_000


def verify_totp_code_step(
    secret: str,
    code: str,
    *,
    for_time: int | None = None,
    step: int = 30,
    digits: int = 6,
    skew: int = 1,
) -> int | None:
    """Return the matched TOTP time-step counter if valid, else None."""
    cleaned = "".join(ch for ch in (code or "") if ch.isdigit())
    if len(cleaned) != digits or not (secret or "").strip():
        return None
    ts = int(time.time()) if for_time is None else int(for_time)
    try:
        for delta in range(-skew, skew + 1):
            target_ts = ts + delta * step
            expected = generate_totp_code(secret, for_time=target_ts, step=step, digits=digits)
            if hmac.compare_digest(cleaned, expected):
                return target_ts // step
    except Exception:
        return None
    return None


def verify_totp_code(
    secret: str,
    code: str,
    *,
    for_time: int | None = None,
    step: int = 30,
    digits: int = 6,
    skew: int = 1,
) -> bool:
    return verify_totp_code_step(secret, code, for_time=for_time, step=step, digits=digits, skew=skew) is not None


def verify_and_consume_totp_code(
    user_key: str,
    secret: str,
    code: str,
    *,
    for_time: int | None = None,
    step: int = 30,
    digits: int = 6,
    skew: int = 1,
) -> bool:
    """Verify TOTP code AND enforce RFC 6238 §5.2 monotonic replay protection per user."""
    matched_step = verify_totp_code_step(secret, code, for_time=for_time, step=step, digits=digits, skew=skew)
    if matched_step is None:
        return False
    uk = (user_key or "").strip().lower()
    if uk:
        last_step = _TOTP_LAST_STEP.get(uk, -1)
        if matched_step <= last_step:
            return False
        if len(_TOTP_LAST_STEP) >= _MAX_TOTP_TRACKED:
            _TOTP_LAST_STEP.pop(next(iter(_TOTP_LAST_STEP)), None)
        _TOTP_LAST_STEP[uk] = matched_step
    return True


def clear_totp_replay_for_user(user_key: str) -> None:
    _TOTP_LAST_STEP.pop((user_key or "").strip().lower(), None)


def reset_totp_replay_cache() -> None:
    _TOTP_LAST_STEP.clear()


def build_totp_uri(username: str, secret: str, issuer: str = "OmniGate") -> str:
    label = quote(f"{issuer}:{username}", safe=":")
    iss = quote(issuer, safe="")
    return f"otpauth://totp/{label}?secret={secret}&issuer={iss}&algorithm=SHA1&digits=6&period=30"


# ==================== Login Brute-Force Rate Limiter ====================


class LoginRateLimiter:
    """登录接口防暴力破解限流与渐进锁定器（支持账号+IP 与单 IP 双维度）"""

    def __init__(self, max_attempts: int = 5, window_seconds: int = 300) -> None:
        self.max_attempts = max_attempts
        self.window_seconds = window_seconds
        self._failures: dict[str, deque[float]] = {}
        self._lockouts: dict[str, float] = {}  # key -> monotonic unlock timestamp

    _MAX_TRACKED_KEYS = 10_000

    def _prune(self, key: str, now: float) -> deque[float]:
        if len(self._failures) > 1000:
            stale_keys = [
                k for k, q in list(self._failures.items()) if not q or now - q[-1] > self.window_seconds * 4
            ]
            for sk in stale_keys:
                self._failures.pop(sk, None)
                self._lockouts.pop(sk, None)
            if len(self._failures) > self._MAX_TRACKED_KEYS:
                overflow = len(self._failures) - self._MAX_TRACKED_KEYS
                oldest = sorted(self._failures.items(), key=lambda kv: kv[1][-1] if kv[1] else 0.0)[:overflow]
                for ok, _ in oldest:
                    self._failures.pop(ok, None)
                    self._lockouts.pop(ok, None)
        dq = self._failures.get(key)
        if dq is None:
            return deque()
        while dq and now - dq[0] > self.window_seconds:
            dq.popleft()
        if not dq:
            self._failures.pop(key, None)
        return dq

    def check_allowed(self, key: str, *, max_attempts: int | None = None) -> tuple[bool, int]:
        now = time.monotonic()
        locked_until = self._lockouts.get(key, 0.0)
        if locked_until > now:
            return False, max(1, int(locked_until - now))
        elif locked_until > 0.0:
            self._lockouts.pop(key, None)
        limit = max_attempts if max_attempts is not None else self.max_attempts
        dq = self._prune(key, now)
        if len(dq) >= limit:
            retry_after = max(1, int(self.window_seconds - (now - dq[0])))
            return False, retry_after
        return True, 0

    def record_failure(self, key: str, *, max_attempts: int | None = None) -> int:
        now = time.monotonic()
        dq = self._prune(key, now)
        dq.append(now)
        self._failures[key] = dq
        limit = max_attempts if max_attempts is not None else self.max_attempts
        if len(dq) >= limit:
            # Progressive lockout: 5m -> 10m -> 20m -> 30m max
            over = len(dq) - limit
            lock_sec = min(1800, self.window_seconds * (2 ** min(over, 3)))
            self._lockouts[key] = max(self._lockouts.get(key, 0.0), now + lock_sec)
        return len(dq)

    def clear(self, key: str) -> None:
        self._failures.pop(key, None)
        self._lockouts.pop(key, None)

    def reset_all(self) -> None:
        self._failures.clear()
        self._lockouts.clear()

    async def check_allowed_async(self, key: str, *, max_attempts: int | None = None) -> tuple[bool, int]:
        from app.core.cluster import cluster_manager

        if cluster_manager.is_distributed:
            try:
                if await cluster_manager.has_flag(f"login_lock:{key}"):
                    return False, self.window_seconds
                limit = max_attempts if max_attempts is not None else self.max_attempts
                cnt = await cluster_manager.sliding_window_count(
                    f"login_fail:{key}",
                    window_seconds=self.window_seconds,
                )
                if cnt >= limit:
                    return False, self.window_seconds
                return True, 0
            except Exception:
                pass
        return self.check_allowed(key, max_attempts=max_attempts)

    async def record_failure_async(self, key: str, *, max_attempts: int | None = None) -> int:
        from app.core.cluster import cluster_manager

        if cluster_manager.is_distributed:
            try:
                limit = max_attempts if max_attempts is not None else self.max_attempts
                cnt = await cluster_manager.sliding_window_hit(
                    f"login_fail:{key}",
                    window_seconds=self.window_seconds,
                    member_id=secrets.token_hex(8),
                )
                if cnt >= limit:
                    over = cnt - limit
                    lock_sec = min(1800, self.window_seconds * (2 ** min(over, 3)))
                    await cluster_manager.set_flag(f"login_lock:{key}", ttl_seconds=lock_sec)
                return cnt
            except Exception:
                pass
        return self.record_failure(key, max_attempts=max_attempts)

    async def clear_async(self, key: str) -> None:
        self.clear(key)
        from app.core.cluster import cluster_manager

        if cluster_manager.is_distributed:
            try:
                await cluster_manager.sliding_window_clear(f"login_fail:{key}")
                await cluster_manager.delete_flag(f"login_lock:{key}")
            except Exception:
                pass


login_rate_limiter = LoginRateLimiter()


# ==================== Upstream SSRF Guard ====================

_BLOCKED_METADATA_HOSTS = {
    "169.254.169.254",
    "169.254.170.2",
    "fd00:ec2::254",
    "metadata.google.internal",
    "metadata.goog",
    "metadata.aliyuncs.com",
    "100.100.100.200",
}


def canonical_http_origin(url: str) -> tuple[str, str, int]:
    """Normalize URL into (scheme, host, port) where ws->http and wss->https for origin pinning."""
    from urllib.parse import urlsplit

    p = urlsplit((url or "").strip())
    raw_scheme = (p.scheme or "").lower()
    norm_scheme = {"wss": "https", "ws": "http"}.get(raw_scheme, raw_scheme)
    host = (p.hostname or "").lower().rstrip(".")
    try:
        port = p.port or (443 if norm_scheme == "https" else 80)
    except ValueError:
        port = 0
    return (norm_scheme, host, port)


def validate_upstream_base_url(
    url: str,
    adapter_type: str = "custom_openai",
    *,
    allow_ws: bool = False,
) -> str:
    """
    校验上游供应商 Base URL 或自定义端点，防止 SSRF 探测云厂商元数据地址、userinfo 走私或非法协议。
    本地 Ollama 允许 loopback 地址；常规供应商禁止 link-local/metadata/0.0.0.0。
    """
    cleaned = (url or "").strip()
    if adapter_type == "mock":
        return cleaned
    if not cleaned:
        return cleaned

    parsed = urlparse(cleaned)
    scheme = (parsed.scheme or "").lower()
    allowed_schemes = {"http", "https", "ws", "wss"} if allow_ws else {"http", "https"}
    if scheme not in allowed_schemes:
        scheme_hint = "http / https / ws / wss" if allow_ws else "http 或 https"
        raise HTTPException(status_code=400, detail=f"上游地址仅支持 {scheme_hint} 协议")

    if parsed.username is not None or parsed.password is not None or "@" in (parsed.netloc or ""):
        raise HTTPException(status_code=400, detail="安全策略拦截：上游地址不允许包含 userinfo (@) 凭据段")

    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if not host:
        raise HTTPException(status_code=400, detail="供应商 Base URL 缺少有效主机名")

    if host in _BLOCKED_METADATA_HOSTS:
        raise HTTPException(status_code=400, detail=f"安全策略拦截：禁止将云元数据地址 ({host}) 配置为上游供应商")

    ip = None
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        # Also catch integer/hex/octal/shorthand IPv4 encodings (e.g. 2852039166, 0xa9fea9fe, 127.1)
        import socket

        try:
            ip = ipaddress.IPv4Address(socket.inet_aton(host))
        except OSError:
            ip = None

    if ip is not None:
        if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
            ip = ip.ipv4_mapped
        if str(ip) in _BLOCKED_METADATA_HOSTS:
            raise HTTPException(status_code=400, detail=f"安全策略拦截：禁止将云元数据地址 ({host}) 配置为上游供应商")
        if ip.is_link_local or ip.is_unspecified or ip.is_multicast:
            raise HTTPException(status_code=400, detail=f"安全策略拦截：禁止将链路本地或保留地址 ({host}) 配置为上游供应商")
        if settings.omnigate_allow_private_upstream_urls:
            return cleaned
        if ip.is_loopback:
            if adapter_type != "ollama":
                raise HTTPException(
                    status_code=400,
                    detail="安全策略拦截：仅本地 Ollama 适配器默认允许 loopback 地址（如需放开请设置 OMNIGATE_ALLOW_PRIVATE_UPSTREAM_URLS=true）",
                )
        elif ip.is_private or ip.is_reserved or not ip.is_global:
            raise HTTPException(
                status_code=400,
                detail=f"安全策略拦截：禁止将内网或保留地址 ({host}) 配置为上游供应商（如需放开请设置 OMNIGATE_ALLOW_PRIVATE_UPSTREAM_URLS=true）",
            )
    else:
        # Hostname (not literal IP) — block localhost and *.localhost (RFC 6761) when private URLs are disallowed
        if not settings.omnigate_allow_private_upstream_urls:
            if (host == "localhost" or host.endswith(".localhost")) and adapter_type != "ollama":
                raise HTTPException(
                    status_code=400,
                    detail="安全策略拦截：仅本地 Ollama 适配器默认允许 localhost（如需放开请设置 OMNIGATE_ALLOW_PRIVATE_UPSTREAM_URLS=true）",
                )
        # B17/D9: Guard against DNS rebinding / wildcard DNS (e.g. 169.254.169.254.nip.io, 100.100.100.200.nip.io)
        # Cloud metadata and link-local/unspecified/multicast targets are ALWAYS blocked even when private URLs are allowed.
        # Allow 198.18.0.0/15 (RFC 2544) which is standard Fake-IP range for Clash/Mihomo/Surge TUN proxies.
        import socket

        _fake_ip_net = ipaddress.ip_network("198.18.0.0/15")
        try:
            infos = socket.getaddrinfo(host, None)
        except OSError:
            infos = []
        for info in infos:
            addr_str = info[4][0]
            try:
                resolved_ip = ipaddress.ip_address(addr_str)
            except ValueError:
                continue
            if isinstance(resolved_ip, ipaddress.IPv6Address) and resolved_ip.ipv4_mapped is not None:
                resolved_ip = resolved_ip.ipv4_mapped
            if isinstance(resolved_ip, ipaddress.IPv4Address) and resolved_ip in _fake_ip_net:
                continue
            if str(resolved_ip) in _BLOCKED_METADATA_HOSTS or resolved_ip.is_link_local or resolved_ip.is_unspecified or resolved_ip.is_multicast:
                raise HTTPException(
                    status_code=400,
                    detail=f"安全策略拦截：域名 {host} 解析到保留/元数据地址 ({resolved_ip})",
                )
            if settings.omnigate_allow_private_upstream_urls:
                continue
            if resolved_ip.is_loopback:
                if adapter_type != "ollama":
                    raise HTTPException(
                        status_code=400,
                        detail=f"安全策略拦截：域名 {host} 解析到本地回环地址 ({resolved_ip})",
                    )
            elif resolved_ip.is_private or resolved_ip.is_reserved or not resolved_ip.is_global:
                raise HTTPException(
                    status_code=400,
                    detail=f"安全策略拦截：域名 {host} 解析到内网或保留地址 ({resolved_ip})",
                )

    return cleaned


async def validate_upstream_base_url_async(
    url: str,
    adapter_type: str = "custom_openai",
    *,
    allow_ws: bool = False,
) -> str:
    """Async wrapper around validate_upstream_base_url so DNS resolution never blocks the event loop."""
    return await asyncio.to_thread(validate_upstream_base_url, url, adapter_type, allow_ws=allow_ws)
