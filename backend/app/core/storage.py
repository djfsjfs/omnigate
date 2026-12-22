from __future__ import annotations

import time
from abc import ABC, abstractmethod
from collections import deque
from dataclasses import dataclass
from typing import Any

from app.config import settings

try:
    import redis.asyncio as aioredis

    _HAS_REDIS = True
except ImportError:
    aioredis = None  # type: ignore[assignment]
    _HAS_REDIS = False


# ==================== ATOMIC REDIS LUA SCRIPTS ====================

# KEYS[1] = rpm_zset_key, KEYS[2] = tpm_zset_key
# ARGV[1] = now_ms, ARGV[2] = window_ms, ARGV[3] = max_rpm, ARGV[4] = max_tpm
# ARGV[5] = est_tokens, ARGV[6] = request_id
# Returns: {allowed(1|0), reject_code(""|rpm|tpm), rpm_count, tpm_used}
_REDIS_RL_CHECK_LUA = """
local rpm_key = KEYS[1]
local tpm_key = KEYS[2]
local now_ms = tonumber(ARGV[1])
local window_ms = tonumber(ARGV[2])
local max_rpm = tonumber(ARGV[3])
local max_tpm = tonumber(ARGV[4])
local est_tokens = tonumber(ARGV[5])
local req_id = ARGV[6]
local cutoff = now_ms - window_ms
local ttl_sec = math.ceil(window_ms / 1000) + 10

redis.call('ZREMRANGEBYSCORE', rpm_key, '-inf', cutoff)
redis.call('ZREMRANGEBYSCORE', tpm_key, '-inf', cutoff)

local cur_rpm = redis.call('ZCARD', rpm_key)
if max_rpm > 0 and cur_rpm >= max_rpm then
    return {0, 'rpm', cur_rpm, 0}
end

local tpm_members = redis.call('ZRANGE', tpm_key, 0, -1)
local used_tpm = 0
for _, m in ipairs(tpm_members) do
    local sep = string.find(m, ':', 1, true)
    if sep then
        local tok = tonumber(string.sub(m, sep + 1)) or 0
        used_tpm = used_tpm + tok
    end
end

if max_tpm > 0 and (used_tpm >= max_tpm or (used_tpm + est_tokens) > max_tpm) then
    return {0, 'tpm', cur_rpm, used_tpm}
end

redis.call('ZADD', rpm_key, now_ms, req_id)
redis.call('EXPIRE', rpm_key, ttl_sec)
redis.call('ZADD', tpm_key, now_ms, req_id .. ':' .. tostring(est_tokens))
redis.call('EXPIRE', tpm_key, ttl_sec)
return {1, '', cur_rpm + 1, used_tpm + est_tokens}
"""

# KEYS[1] = tpm_zset_key
# ARGV[1] = request_id, ARGV[2] = actual_tokens, ARGV[3] = ttl_sec
_REDIS_RL_RECONCILE_LUA = """
local tpm_key = KEYS[1]
local req_id = ARGV[1]
local actual_tokens = tonumber(ARGV[2]) or 0
local ttl_sec = tonumber(ARGV[3]) or 70
local prefix = req_id .. ':'
local items = redis.call('ZRANGE', tpm_key, 0, -1, 'WITHSCORES')
for i = 1, #items, 2 do
    local member = items[i]
    local score = items[i + 1]
    if string.sub(member, 1, #prefix) == prefix then
        redis.call('ZREM', tpm_key, member)
        if actual_tokens > 0 then
            redis.call('ZADD', tpm_key, score, prefix .. tostring(actual_tokens))
            redis.call('EXPIRE', tpm_key, ttl_sec)
        end
        return 1
    end
end
return 0
"""


# ==================== RATE LIMIT BACKENDS ====================


class RateLimitBackend(ABC):
    backend_name: str = "memory"

    @abstractmethod
    async def check_and_reserve(
        self,
        *,
        rpm_bucket: str,
        tpm_bucket: str,
        max_rpm: int,
        max_tpm: int,
        est_tokens: int,
        window_sec: int,
        request_id: str,
    ) -> tuple[bool, str, int, int]:
        """Returns (allowed, reject_kind[''|'rpm'|'tpm'], cur_rpm, cur_tpm)"""

    @abstractmethod
    async def reconcile_tpm(
        self,
        *,
        bucket: str,
        request_id: str,
        actual_tokens: int,
        window_sec: int,
    ) -> None:
        pass

    @abstractmethod
    def get_usage_sync(self, bucket: str, window_sec: int = 60) -> tuple[int, int]:
        pass

    @abstractmethod
    def reset_sync(self) -> None:
        pass


class MemoryRateLimitBackend(RateLimitBackend):
    backend_name = "memory"

    def __init__(self) -> None:
        self._rpm_windows: dict[str, deque[float]] = {}
        # entries: [timestamp, tokens, request_id]
        self._tpm_windows: dict[str, deque[list[Any]]] = {}

    def _prune_rpm(self, bucket: str, now: float, window_sec: int) -> deque[float]:
        dq = self._rpm_windows.setdefault(bucket, deque())
        while dq and now - dq[0] > window_sec:
            dq.popleft()
        return dq

    def _prune_tpm(self, bucket: str, now: float, window_sec: int) -> deque[list[Any]]:
        dq = self._tpm_windows.setdefault(bucket, deque())
        while dq and now - dq[0][0] > window_sec:
            dq.popleft()
        return dq

    async def check_and_reserve(
        self,
        *,
        rpm_bucket: str,
        tpm_bucket: str,
        max_rpm: int,
        max_tpm: int,
        est_tokens: int,
        window_sec: int,
        request_id: str,
    ) -> tuple[bool, str, int, int]:
        now = time.monotonic()
        rpm_dq = self._prune_rpm(rpm_bucket, now, window_sec)
        tpm_dq = self._prune_tpm(tpm_bucket, now, window_sec)

        if max_rpm > 0 and len(rpm_dq) >= max_rpm:
            return False, "rpm", len(rpm_dq), int(sum(e[1] for e in tpm_dq))

        used_tpm = int(sum(e[1] for e in tpm_dq))
        if max_tpm > 0 and (used_tpm >= max_tpm or used_tpm + est_tokens > max_tpm):
            return False, "tpm", len(rpm_dq), used_tpm

        rpm_dq.append(now)
        tpm_dq.append([now, est_tokens, request_id])
        return True, "", len(rpm_dq), used_tpm + est_tokens

    async def reconcile_tpm(
        self,
        *,
        bucket: str,
        request_id: str,
        actual_tokens: int,
        window_sec: int,
    ) -> None:
        tpm_dq = self._tpm_windows.get(bucket)
        if not tpm_dq:
            return
        for entry in reversed(tpm_dq):
            if entry[2] == request_id:
                entry[1] = max(0, actual_tokens)
                break

    def get_usage_sync(self, bucket: str, window_sec: int = 60) -> tuple[int, int]:
        now = time.monotonic()
        rpm_dq = self._prune_rpm(bucket, now, window_sec)
        tpm_dq = self._prune_tpm(bucket, now, window_sec)
        return len(rpm_dq), int(sum(entry[1] for entry in tpm_dq))

    def reset_sync(self) -> None:
        self._rpm_windows.clear()
        self._tpm_windows.clear()


class RedisRateLimitBackend(RateLimitBackend):
    backend_name = "redis"

    def __init__(self, redis_url: str, client: Any | None = None) -> None:
        self._redis_url = redis_url
        self._client = client or aioredis.from_url(redis_url, decode_responses=True)
        self._check_script = self._client.register_script(_REDIS_RL_CHECK_LUA)
        self._reconcile_script = self._client.register_script(_REDIS_RL_RECONCILE_LUA)

    async def check_and_reserve(
        self,
        *,
        rpm_bucket: str,
        tpm_bucket: str,
        max_rpm: int,
        max_tpm: int,
        est_tokens: int,
        window_sec: int,
        request_id: str,
    ) -> tuple[bool, str, int, int]:
        now_ms = int(time.time() * 1000)
        window_ms = max(1000, int(window_sec) * 1000)
        res = await self._check_script(
            keys=[f"omnigate:rl:rpm:{rpm_bucket}", f"omnigate:rl:tpm:{tpm_bucket}"],
            args=[now_ms, window_ms, max_rpm, max_tpm, est_tokens, request_id],
        )
        allowed = bool(int(res[0]))
        reject_kind = str(res[1] or "")
        cur_rpm = int(res[2])
        cur_tpm = int(res[3])
        return allowed, reject_kind, cur_rpm, cur_tpm

    async def reconcile_tpm(
        self,
        *,
        bucket: str,
        request_id: str,
        actual_tokens: int,
        window_sec: int,
    ) -> None:
        await self._reconcile_script(
            keys=[f"omnigate:rl:tpm:{bucket}"],
            args=[request_id, max(0, actual_tokens), max(10, int(window_sec) + 10)],
        )

    def get_usage_sync(self, bucket: str, window_sec: int = 60) -> tuple[int, int]:
        return 0, 0

    def reset_sync(self) -> None:
        pass


# ==================== CACHE BACKENDS ====================


@dataclass
class _MemCacheItem:
    text: str
    expires_at: float


class CacheBackend(ABC):
    backend_name: str = "memory"

    @abstractmethod
    async def get(self, key: str) -> str | None:
        pass

    @abstractmethod
    async def set(self, key: str, value: str, ttl_seconds: int, max_entries: int) -> int:
        """Returns approximate entry count after write."""

    @abstractmethod
    async def clear(self) -> None:
        pass

    @abstractmethod
    def clear_sync(self) -> None:
        pass


class MemoryCacheBackend(CacheBackend):
    backend_name = "memory"

    def __init__(self) -> None:
        self._store: dict[str, _MemCacheItem] = {}

    async def get(self, key: str) -> str | None:
        entry = self._store.get(key)
        if entry is None:
            return None
        if entry.expires_at > time.monotonic():
            return entry.text
        self._store.pop(key, None)
        return None

    async def set(self, key: str, value: str, ttl_seconds: int, max_entries: int) -> int:
        if len(self._store) >= max_entries and key not in self._store:
            oldest_key = next(iter(self._store))
            self._store.pop(oldest_key, None)
        self._store[key] = _MemCacheItem(text=value, expires_at=time.monotonic() + ttl_seconds)
        return len(self._store)

    async def clear(self) -> None:
        self._store.clear()

    def clear_sync(self) -> None:
        self._store.clear()


class RedisCacheBackend(CacheBackend):
    backend_name = "redis"

    def __init__(self, redis_url: str, client: Any | None = None) -> None:
        self._redis_url = redis_url
        self._client = client or aioredis.from_url(redis_url, decode_responses=True)

    async def get(self, key: str) -> str | None:
        val = await self._client.get(f"omnigate:cache:{key}")
        return str(val) if val is not None else None

    async def set(self, key: str, value: str, ttl_seconds: int, max_entries: int) -> int:
        await self._client.setex(f"omnigate:cache:{key}", max(1, int(ttl_seconds)), value)
        return 1

    async def clear(self) -> None:
        keys = [k async for k in self._client.scan_iter(match="omnigate:cache:*")]
        if keys:
            await self._client.delete(*keys)

    def clear_sync(self) -> None:
        pass


# ==================== BACKEND FACTORIES ====================


def create_rate_limit_backend() -> RateLimitBackend:
    url = (settings.omnigate_redis_url or "").strip()
    if url and _HAS_REDIS:
        return RedisRateLimitBackend(url)
    return MemoryRateLimitBackend()


def create_cache_backend() -> CacheBackend:
    url = (settings.omnigate_redis_url or "").strip()
    if url and _HAS_REDIS:
        return RedisCacheBackend(url)
    return MemoryCacheBackend()


def get_storage_mode() -> str:
    url = (settings.omnigate_redis_url or "").strip()
    return "redis" if (url and _HAS_REDIS) else "memory"
