from __future__ import annotations

import asyncio
import httpx

_client: httpx.AsyncClient | None = None
_client_loop: asyncio.AbstractEventLoop | None = None


def _current_loop() -> asyncio.AbstractEventLoop | None:
    try:
        return asyncio.get_running_loop()
    except RuntimeError:
        return None


def get_http_client() -> httpx.AsyncClient:
    """
    全局共享的异步 HTTP 连接池（复用 DNS / TCP / TLS Keep-Alive），
    自动感知当前 asyncio 事件循环，防止跨循环关闭或竞态错误。
    """
    global _client, _client_loop
    loop = _current_loop()
    if (
        _client is None
        or _client.is_closed
        or (_client_loop is not None and loop is not None and _client_loop is not loop)
        or (_client_loop is not None and _client_loop.is_closed())
    ):
        old_client = _client
        old_loop = _client_loop
        if old_client is not None and not old_client.is_closed:
            try:
                if old_loop is not None and old_loop.is_running():
                    old_loop.call_soon_threadsafe(lambda c=old_client, lp=old_loop: lp.create_task(c.aclose()))
                elif loop is not None and loop.is_running():
                    loop.create_task(old_client.aclose())
            except Exception:
                pass
        _client = httpx.AsyncClient(
            limits=httpx.Limits(
                max_connections=200,
                max_keepalive_connections=50,
                keepalive_expiry=30.0,
            ),
            http2=False,
            follow_redirects=False,
        )
        _client_loop = loop
    return _client


async def close_http_client() -> None:
    global _client, _client_loop
    client = _client
    _client = None
    _client_loop = None
    if client is not None and not client.is_closed:
        await client.aclose()
