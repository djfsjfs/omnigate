from __future__ import annotations

import json
import secrets
import time
from typing import Any
from urllib.parse import urlencode

import httpx
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.http_client import get_http_client
from app.core.security import decrypt_secret, encrypt_secret, validate_upstream_base_url_async
from app.db.models import SystemSetting

SSO_SETTING_KEY = "sso_config"
_MAX_SSO_STATES = 2000

SSO_PRESETS: dict[str, dict[str, str]] = {
    "oidc": {
        "label": "企业 OIDC / OAuth2 单点登录",
        "authorize_url": "https://sso.company.com/oauth2/authorize",
        "token_url": "https://sso.company.com/oauth2/token",
        "userinfo_url": "https://sso.company.com/oauth2/userinfo",
        "scope": "openid profile email",
    },
    "feishu": {
        "label": "飞书企业登录",
        "authorize_url": "https://open.feishu.cn/open-apis/authen/v1/authorize",
        "token_url": "https://open.feishu.cn/open-apis/authen/v2/oauth/token",
        "userinfo_url": "https://open.feishu.cn/open-apis/authen/v1/user_info",
        "scope": "contact:user.email:readonly",
    },
    "dingtalk": {
        "label": "钉钉企业登录",
        "authorize_url": "https://login.dingtalk.com/oauth2/auth",
        "token_url": "https://api.dingtalk.com/v1.0/oauth2/userAccessToken",
        "userinfo_url": "https://api.dingtalk.com/v1.0/contact/users/me",
        "scope": "openid",
    },
    "wecom": {
        "label": "企业微信扫码登录",
        "authorize_url": "https://login.work.weixin.qq.com/wwlogin/sso/login",
        "token_url": "https://qyapi.weixin.qq.com/cgi-bin/gettoken",
        "userinfo_url": "https://qyapi.weixin.qq.com/cgi-bin/auth/getuserinfo",
        "scope": "snsapi_base",
    },
}

# CSRF state tokens: state -> expires_at
_SSO_STATES: dict[str, float] = {}


def issue_sso_state(ttl_sec: int = 300) -> str:
    now = time.time()
    for k in [k for k, exp in list(_SSO_STATES.items()) if exp < now]:
        _SSO_STATES.pop(k, None)
    if len(_SSO_STATES) >= _MAX_SSO_STATES:
        overflow = len(_SSO_STATES) - _MAX_SSO_STATES + 1
        for k, _ in sorted(_SSO_STATES.items(), key=lambda kv: kv[1])[:overflow]:
            _SSO_STATES.pop(k, None)
    st = secrets.token_urlsafe(24)
    _SSO_STATES[st] = now + ttl_sec
    return st


def consume_sso_state(state: str) -> bool:
    exp = _SSO_STATES.pop((state or "").strip(), None)
    return exp is not None and exp >= time.time()


async def load_sso_config(db: AsyncSession, *, mask_secret: bool = False) -> dict[str, Any]:
    cfg: dict[str, Any] = {
        "enabled": False,
        "provider_type": "oidc",
        "display_name": "企业 OIDC 单点登录",
        "client_id": "",
        "client_secret": "",
        "authorize_url": SSO_PRESETS["oidc"]["authorize_url"],
        "token_url": SSO_PRESETS["oidc"]["token_url"],
        "userinfo_url": SSO_PRESETS["oidc"]["userinfo_url"],
        "redirect_uri": "http://127.0.0.1:8080/api/auth/sso/callback",
        "scope": "openid profile email",
        "default_role": "developer",
        "auto_create_user": True,
    }
    row = await db.get(SystemSetting, SSO_SETTING_KEY)
    if row and row.value_json:
        try:
            saved = json.loads(row.value_json)
            if isinstance(saved, dict):
                for k in (
                    "enabled",
                    "provider_type",
                    "display_name",
                    "client_id",
                    "authorize_url",
                    "token_url",
                    "userinfo_url",
                    "redirect_uri",
                    "scope",
                    "default_role",
                    "auto_create_user",
                ):
                    if k in saved and saved[k] is not None:
                        cfg[k] = saved[k]
                if saved.get("client_secret_enc"):
                    cfg["client_secret"] = decrypt_secret(str(saved["client_secret_enc"]))
        except json.JSONDecodeError:
            pass
    cfg["configured"] = bool(cfg["enabled"] and cfg["client_id"] and cfg["authorize_url"])
    if mask_secret:
        cfg["has_secret"] = bool(cfg.get("client_secret"))
        cfg["client_secret"] = ""
    return cfg


async def save_sso_config(db: AsyncSession, payload: dict[str, Any]) -> dict[str, Any]:
    from urllib.parse import urlparse

    cur = await load_sso_config(db, mask_secret=False)
    ptype = str(payload.get("provider_type", cur["provider_type"]) or "oidc").strip().lower()
    if ptype not in SSO_PRESETS:
        ptype = "oidc"
    enabled_flag = bool(payload.get("enabled", cur["enabled"]))
    auth_url = str(payload.get("authorize_url", cur["authorize_url"]) or SSO_PRESETS[ptype]["authorize_url"]).strip()
    token_url = str(payload.get("token_url", cur["token_url"]) or SSO_PRESETS[ptype]["token_url"]).strip()
    userinfo_url = str(payload.get("userinfo_url", cur["userinfo_url"]) or SSO_PRESETS[ptype]["userinfo_url"]).strip()

    # B4 / R5: Clear stored client_secret if token_url or userinfo_url origin changed (case-insensitive)
    def _norm_origin(u: str) -> tuple[str, str]:
        p = urlparse(str(u or ""))
        return (p.scheme.lower(), p.netloc.lower())

    old_origins = (_norm_origin(str(cur.get("token_url") or "")), _norm_origin(str(cur.get("userinfo_url") or "")))
    new_origins = (_norm_origin(token_url), _norm_origin(userinfo_url))
    new_sec = payload.get("client_secret")
    if new_sec is not None and str(new_sec).strip():
        final_sec = str(new_sec).strip()
    elif old_origins != new_origins:
        final_sec = ""
    else:
        final_sec = str(cur.get("client_secret") or "")

    if enabled_flag:
        for u in (auth_url, token_url, userinfo_url):
            if u:
                await validate_upstream_base_url_async(u, "custom_openai")
    def_role = str(payload.get("default_role", cur["default_role"]) or "developer").strip()
    if def_role.lower() in {"super_admin", "admin"}:
        def_role = "developer"
    else:
        from sqlalchemy import select as _select
        from app.db.models import Role as _Role

        role_row = (await db.execute(_select(_Role).where(_Role.code == def_role))).scalar_one_or_none()
        if role_row is not None:
            try:
                perms = json.loads(role_row.permissions_json or "[]")
            except json.JSONDecodeError:
                perms = []
            if "*" in perms:
                def_role = "developer"
    stored = {
        "enabled": enabled_flag,
        "provider_type": ptype,
        "display_name": str(payload.get("display_name") or SSO_PRESETS[ptype]["label"]).strip(),
        "client_id": str(payload.get("client_id", cur["client_id"]) or "").strip(),
        "client_secret_enc": encrypt_secret(final_sec) if final_sec else "",
        "authorize_url": auth_url,
        "token_url": token_url,
        "userinfo_url": userinfo_url,
        "redirect_uri": str(payload.get("redirect_uri", cur["redirect_uri"]) or "").strip(),
        "scope": str(payload.get("scope", cur["scope"]) or SSO_PRESETS[ptype]["scope"]).strip(),
        "default_role": def_role,
        "auto_create_user": bool(payload.get("auto_create_user", cur["auto_create_user"])),
    }
    row = await db.get(SystemSetting, SSO_SETTING_KEY)
    if row is None:
        db.add(SystemSetting(key=SSO_SETTING_KEY, value_json=json.dumps(stored, ensure_ascii=False)))
    else:
        row.value_json = json.dumps(stored, ensure_ascii=False)
    await db.commit()
    return await load_sso_config(db, mask_secret=True)


def build_sso_authorize_url(cfg: dict[str, Any], state: str) -> str:
    ptype = str(cfg.get("provider_type") or "oidc").strip().lower()
    auth_url = str(cfg["authorize_url"])
    if ptype == "wecom":
        params: dict[str, str] = {
            "appid": cfg["client_id"],
            "redirect_uri": cfg["redirect_uri"],
            "state": state,
        }
        if "login_type=" not in auth_url:
            params["login_type"] = "CorpApp"
    else:
        params = {
            "response_type": "code",
            "client_id": cfg["client_id"],
            "redirect_uri": cfg["redirect_uri"],
            "scope": cfg.get("scope") or "openid profile email",
            "state": state,
        }
        if ptype == "dingtalk":
            params["prompt"] = "consent"
    sep = "&" if "?" in auth_url else "?"
    return f"{auth_url}{sep}{urlencode(params)}"


async def exchange_sso_code_for_user(cfg: dict[str, Any], code: str) -> dict[str, Any]:
    """Exchange OAuth2/OIDC/Feishu/DingTalk/WeCom code for access_token & user profile."""
    for u in (cfg.get("token_url"), cfg.get("userinfo_url")):
        if u:
            await validate_upstream_base_url_async(str(u), "custom_openai")
    client = get_http_client()
    ptype = str(cfg.get("provider_type") or "oidc").strip().lower()

    if ptype == "dingtalk":
        token_resp = await client.post(
            cfg["token_url"],
            json={
                "clientId": cfg["client_id"],
                "clientSecret": cfg["client_secret"],
                "code": code,
                "grantType": "authorization_code",
            },
            headers={"Accept": "application/json", "Content-Type": "application/json"},
            timeout=httpx.Timeout(12.0),
        )
        if token_resp.status_code >= 400:
            raise ValueError(f"钉钉 Token 换取失败 (HTTP {token_resp.status_code}): {token_resp.text[:200]}")
        tok_json = token_resp.json()
        access_token = tok_json.get("accessToken") or tok_json.get("access_token")
        if not access_token:
            raise ValueError("钉钉 SSO 响应缺少 accessToken")
        info_resp = await client.get(
            cfg["userinfo_url"],
            headers={"x-acs-dingtalk-access-token": str(access_token), "Accept": "application/json"},
            timeout=httpx.Timeout(12.0),
        )
    elif ptype == "feishu":
        token_resp = await client.post(
            cfg["token_url"],
            json={
                "grant_type": "authorization_code",
                "code": code,
                "client_id": cfg["client_id"],
                "client_secret": cfg["client_secret"],
                "redirect_uri": cfg["redirect_uri"],
            },
            headers={"Accept": "application/json", "Content-Type": "application/json"},
            timeout=httpx.Timeout(12.0),
        )
        if token_resp.status_code >= 400:
            raise ValueError(f"飞书 Token 换取失败 (HTTP {token_resp.status_code}): {token_resp.text[:200]}")
        tok_json = token_resp.json()
        if isinstance(tok_json, dict) and tok_json.get("code") not in (None, 0, "0"):
            raise ValueError(f"飞书 Token 换取错误 (code={tok_json.get('code')}): {tok_json.get('msg') or ''}")
        access_token = tok_json.get("access_token") or (tok_json.get("data") or {}).get("access_token")
        if not access_token:
            raise ValueError("飞书 SSO 响应缺少 access_token")
        info_resp = await client.get(
            cfg["userinfo_url"],
            headers={"Authorization": f"Bearer {access_token}", "Accept": "application/json"},
            timeout=httpx.Timeout(12.0),
        )
    elif ptype == "wecom":
        token_resp = await client.get(
            cfg["token_url"],
            params={"corpid": cfg["client_id"], "corpsecret": cfg["client_secret"]},
            headers={"Accept": "application/json"},
            timeout=httpx.Timeout(12.0),
        )
        if token_resp.status_code >= 400:
            raise ValueError(f"企业微信 Token 换取失败 (HTTP {token_resp.status_code}): {token_resp.text[:200]}")
        tok_json = token_resp.json()
        if isinstance(tok_json, dict) and tok_json.get("errcode") not in (None, 0, "0"):
            raise ValueError(f"企业微信 Token 换取错误 (errcode={tok_json.get('errcode')}): {tok_json.get('errmsg') or ''}")
        access_token = tok_json.get("access_token")
        if not access_token:
            raise ValueError("企业微信响应缺少 access_token")
        info_resp = await client.get(
            cfg["userinfo_url"],
            params={"access_token": access_token, "code": code},
            headers={"Accept": "application/json"},
            timeout=httpx.Timeout(12.0),
        )
    else:
        token_resp = await client.post(
            cfg["token_url"],
            data={
                "grant_type": "authorization_code",
                "code": code,
                "client_id": cfg["client_id"],
                "client_secret": cfg["client_secret"],
                "redirect_uri": cfg["redirect_uri"],
            },
            headers={"Accept": "application/json"},
            timeout=httpx.Timeout(12.0),
        )
        if token_resp.status_code >= 400:
            raise ValueError(f"Token 换取失败 (HTTP {token_resp.status_code}): {token_resp.text[:200]}")
        tok_json = token_resp.json()
        if isinstance(tok_json, dict) and tok_json.get("error"):
            raise ValueError(f"SSO Token 换取错误: {tok_json.get('error_description') or tok_json.get('error')}")
        access_token = tok_json.get("access_token") or (tok_json.get("data") or {}).get("access_token")
        if not access_token:
            raise ValueError("SSO 响应缺少 access_token")
        info_resp = await client.get(
            cfg["userinfo_url"],
            headers={"Authorization": f"Bearer {access_token}", "Accept": "application/json"},
            timeout=httpx.Timeout(12.0),
        )

    if info_resp.status_code >= 400:
        raise ValueError(f"拉取用户信息失败 (HTTP {info_resp.status_code}): {info_resp.text[:200]}")
    info = info_resp.json()
    if not isinstance(info, dict):
        raise ValueError("SSO 用户信息响应格式无效")
    if info.get("errcode") not in (None, 0, "0"):
        raise ValueError(f"SSO 拉取用户信息失败 (errcode={info.get('errcode')}): {info.get('errmsg') or ''}")
    if ptype in {"feishu", "dingtalk"} and info.get("code") not in (None, 0, "0"):
        raise ValueError(f"SSO 拉取用户信息失败 (code={info.get('code')}): {info.get('msg') or info.get('message') or ''}")
    if info.get("error"):
        raise ValueError(f"SSO 拉取用户信息失败: {info.get('error_description') or info.get('error')}")
    profile = info.get("data") if isinstance(info.get("data"), dict) else info
    email = str(profile.get("email") or profile.get("enterprise_email") or "").strip().lower()
    explicit_user = (
        profile.get("preferred_username")
        or profile.get("username")
        or profile.get("userid")
        or profile.get("UserId")
    )
    derived_from_email = False
    if explicit_user:
        raw_user = explicit_user
    elif email:
        raw_user = email.split("@")[0]
        derived_from_email = True
    else:
        raw_user = (
            profile.get("sub")
            or profile.get("open_id")
            or profile.get("openid")
            or profile.get("openId")
            or profile.get("unionId")
            or ""
        )
    clean_user = str(raw_user).strip()[:60]
    if not clean_user:
        raise ValueError("SSO 用户信息缺少有效身份标识，拒绝登录")
    display_name = str(profile.get("name") or profile.get("nick") or clean_user).strip()
    return {
        "username": clean_user,
        "display_name": display_name[:80],
        "email": email[:120],
        "derived_from_email": derived_from_email,
    }
