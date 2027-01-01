from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import Any

from app.core.cluster.base import ClusterBackend, EventCallback

logger = logging.getLogger("omnigate.cluster.redis")

try:
    import redis.asyncio as aioredis

    _HAS_REDIS = True
except ImportError:
    aioredis = None  # type: ignore[assignment]
    _HAS_REDIS = False


# ==================== ATOMIC REDIS LUA SCRIPTS ====================

_LUA_RELEASE_LOCK = """
if redis.call('GET', KEYS[1]) == ARGV[1] then
    return redis.call('DEL', KEYS[1])
end
return 0
"""

# KEYS[1] = concurrency zset
# ARGV[1] = now_ms, ARGV[2] = stale_ms, ARGV[3] = max_concurrency, ARGV[4] = request_id, ARGV[5] = ttl_sec
_LUA_CONCURRENCY_ACQUIRE = """
local key = KEYS[1]
local now_ms = tonumber(ARGV[1])
local stale_ms = tonumber(ARGV[2])
local max_c = tonumber(ARGV[3])
local req_id = ARGV[4]
local ttl_sec = tonumber(ARGV[5])
redis.call('ZREMRANGEBYSCORE', key, '-inf', now_ms - stale_ms)
local exists = redis.call('ZSCORE', key, req_id)
local cur = redis.call('ZCARD', key)
if max_c > 0 and cur >= max_c and not exists then
    return {0, cur}
end
redis.call('ZADD', key, now_ms, req_id)
redis.call('EXPIRE', key, ttl_sec)
return {1, redis.call('ZCARD', key)}
"""

# KEYS[1] = budget zset (member = req_id, score = ts_ms), KEYS[2] = budget hash (field = req_id, val = amount_micro)
# ARGV[1] = now_ms, ARGV[2] = stale_ms, ARGV[3] = amount_micro, ARGV[4] = limit_micro, ARGV[5] = req_id, ARGV[6] = ttl_sec
_LUA_BUDGET_RESERVE = """
local zkey = KEYS[1]
local hkey = KEYS[2]
local now_ms = tonumber(ARGV[1])
local stale_ms = tonumber(ARGV[2])
local req_amt = tonumber(ARGV[3]) or 0
local limit_amt = tonumber(ARGV[4]) or 0
local req_id = ARGV[5]
local ttl_sec = tonumber(ARGV[6])

local expired = redis.call('ZRANGEBYSCORE', zkey, '-inf', now_ms - stale_ms)
for _, eid in ipairs(expired) do
    redis.call('ZREM', zkey, eid)
    redis.call('HDEL', hkey, eid)
end

local existing = tonumber(redis.call('HGET', hkey, req_id)) or 0
local vals = redis.call('HVALS', hkey)
local total = 0
for _, v in ipairs(vals) do
    total = total + (tonumber(v) or 0)
end
local other_total = total - existing
if req_amt > 0 and (other_total + req_amt) > limit_amt then
    return {0, total}
end
redis.call('ZADD', zkey, now_ms, req_id)
redis.call('HSET', hkey, req_id, tostring(req_amt))
redis.call('EXPIRE', zkey, ttl_sec)
redis.call('EXPIRE', hkey, ttl_sec)
return {1, other_total + req_amt}
"""

# KEYS[1] = budget zset, KEYS[2] = budget hash
# ARGV[1] = now_ms, ARGV[2] = stale_ms
_LUA_BUDGET_SUM = """
local zkey = KEYS[1]
local hkey = KEYS[2]
local now_ms = tonumber(ARGV[1])
local stale_ms = tonumber(ARGV[2])
local expired = redis.call('ZRANGEBYSCORE', zkey, '-inf', now_ms - stale_ms)
for _, eid in ipairs(expired) do
    redis.call('ZREM', zkey, eid)
    redis.call('HDEL', hkey, eid)
end
local vals = redis.call('HVALS', hkey)
local total = 0
for _, v in ipairs(vals) do
    total = total + (tonumber(v) or 0)
end
return total
"""

# KEYS[1] = sliding window zset
# ARGV[1] = now_ms, ARGV[2] = window_ms, ARGV[3] = member_id, ARGV[4] = ttl_sec
_LUA_SW_HIT = """
local key = KEYS[1]
local now_ms = tonumber(ARGV[1])
local window_ms = tonumber(ARGV[2])
local member_id = ARGV[3]
local ttl_sec = tonumber(ARGV[4])
redis.call('ZREMRANGEBYSCORE', key, '-inf', now_ms - window_ms)
redis.call('ZADD', key, now_ms, member_id)
redis.call('EXPIRE', key, ttl_sec)
return redis.call('ZCARD', key)
"""


class RedisClusterBackend(ClusterBackend):
    """Distributed coordination backend powered by Redis (atomic Lua + Pub/Sub)."""

    backend_name = "redis"
    is_distributed = True

    _EVENT_CHANNEL = "omnigate:cluster:events"
    _MICRO_SCALE = 1_000_000

    def __init__(self, redis_url: str, *, client: Any | None = None) -> None:
        if client is None and not _HAS_REDIS:
            raise RuntimeError("启用 Redis 分布式协调需要安装 redis>=5.2.0（pip install 'redis>=5.2.0'）")
        self._redis_url = redis_url
        self._owns_client = client is None
        self._client = client or aioredis.from_url(redis_url, decode_responses=True)
        self._release_lock_script = self._client.register_script(_LUA_RELEASE_LOCK)
        self._concurrency_acquire_script = self._client.register_script(_LUA_CONCURRENCY_ACQUIRE)
        self._budget_reserve_script = self._client.register_script(_LUA_BUDGET_RESERVE)
        self._budget_sum_script = self._client.register_script(_LUA_BUDGET_SUM)
        self._sw_hit_script = self._client.register_script(_LUA_SW_HIT)
        self._sub_task: asyncio.Task[Any] | None = None
        self._sub_stop: asyncio.Event | None = None

    @staticmethod
    def _k(kind: str, name: str) -> str:
        # Use hash-tag so multi-key Lua scripts for the same logical bucket share a Redis Cluster slot
        return f"omnigate:cluster:{{{name}}}:{kind}"

    async def acquire_lock(self, name: str, *, ttl_ms: int, token: str) -> bool:
        res = await self._client.set(self._k("lock", name), token, px=max(100, int(ttl_ms)), nx=True)
        return bool(res)

    async def release_lock(self, name: str, *, token: str) -> bool:
        res = await self._release_lock_script(keys=[self._k("lock", name)], args=[token])
        return bool(int(res or 0))

    async def set_flag(self, key: str, *, ttl_seconds: int, value: str = "1") -> None:
        await self._client.setex(self._k("flag", key), max(1, int(ttl_seconds)), value)

    async def has_flag(self, key: str) -> bool:
        val = await self._client.exists(self._k("flag", key))
        return bool(int(val or 0))

    async def delete_flag(self, key: str) -> None:
        await self._client.delete(self._k("flag", key))

    async def sliding_window_count(self, key: str, *, window_seconds: int) -> int:
        now_ms = int(time.time() * 1000)
        cutoff = now_ms - max(1, int(window_seconds)) * 1000
        rk = self._k("sw", key)
        await self._client.zremrangebyscore(rk, "-inf", cutoff)
        return int(await self._client.zcard(rk) or 0)

    async def sliding_window_hit(
        self,
        key: str,
        *,
        window_seconds: int,
        member_id: str,
    ) -> int:
        now_ms = int(time.time() * 1000)
        win_sec = max(1, int(window_seconds))
        res = await self._sw_hit_script(
            keys=[self._k("sw", key)],
            args=[now_ms, win_sec * 1000, member_id, win_sec + 15],
        )
        return int(res or 0)

    async def sliding_window_clear(self, key: str) -> None:
        await self._client.delete(self._k("sw", key))

    async def acquire_concurrency_slot(
        self,
        bucket: str,
        request_id: str,
        *,
        max_concurrency: int,
        stale_ttl_seconds: int = 600,
    ) -> tuple[bool, int]:
        now_ms = int(time.time() * 1000)
        stale_sec = max(30, int(stale_ttl_seconds))
        res = await self._concurrency_acquire_script(
            keys=[self._k("conc", bucket)],
            args=[now_ms, stale_sec * 1000, int(max_concurrency), request_id, stale_sec + 30],
        )
        return bool(int(res[0])), int(res[1])

    async def release_concurrency_slot(self, bucket: str, request_id: str) -> None:
        await self._client.zrem(self._k("conc", bucket), request_id)

    async def get_concurrency_count(self, bucket: str, *, stale_ttl_seconds: int = 600) -> int:
        now_ms = int(time.time() * 1000)
        rk = self._k("conc", bucket)
        await self._client.zremrangebyscore(rk, "-inf", now_ms - max(30, int(stale_ttl_seconds)) * 1000)
        return int(await self._client.zcard(rk) or 0)

    async def reserve_budget_amount(
        self,
        bucket: str,
        request_id: str,
        *,
        amount: float,
        available_limit: float,
        stale_ttl_seconds: int = 600,
    ) -> tuple[bool, float]:
        now_ms = int(time.time() * 1000)
        stale_sec = max(30, int(stale_ttl_seconds))
        amt_micro = max(0, int(round(float(amount) * self._MICRO_SCALE)))
        lim_micro = max(0, int(round(float(available_limit) * self._MICRO_SCALE)))
        res = await self._budget_reserve_script(
            keys=[self._k("budz", bucket), self._k("budh", bucket)],
            args=[now_ms, stale_sec * 1000, amt_micro, lim_micro, request_id, stale_sec + 30],
        )
        return bool(int(res[0])), round(int(res[1]) / self._MICRO_SCALE, 6)

    async def release_budget_amount(self, bucket: str, request_id: str) -> None:
        await self._client.zrem(self._k("budz", bucket), request_id)
        await self._client.hdel(self._k("budh", bucket), request_id)

    async def get_reserved_budget(self, bucket: str, *, stale_ttl_seconds: int = 600) -> float:
        now_ms = int(time.time() * 1000)
        stale_sec = max(30, int(stale_ttl_seconds))
        total_micro = await self._budget_sum_script(
            keys=[self._k("budz", bucket), self._k("budh", bucket)],
            args=[now_ms, stale_sec * 1000],
        )
        return round(int(total_micro or 0) / self._MICRO_SCALE, 6)

    async def publish_event(self, scope: str, payload: dict[str, Any]) -> None:
        msg = json.dumps({"scope": scope, "payload": payload}, ensure_ascii=False, separators=(",", ":"))
        await self._client.publish(self._EVENT_CHANNEL, msg)

    async def start_subscriber(self, callback: EventCallback) -> None:
        if self._sub_task is not None and not self._sub_task.done():
            return
        self._sub_stop = asyncio.Event()

        async def _listen_loop() -> None:
            backoff = 1.0
            while self._sub_stop is not None and not self._sub_stop.is_set():
                pubsub = None
                try:
                    pubsub = self._client.pubsub()
                    await pubsub.subscribe(self._EVENT_CHANNEL)
                    backoff = 1.0
                    while not self._sub_stop.is_set():
                        msg = await pubsub.get_message(ignore_subscribe_messages=True, timeout=1.0)
                        if not msg or msg.get("type") != "message":
                            await asyncio.sleep(0.05)
                            continue
                        raw = msg.get("data")
                        if not isinstance(raw, str):
                            continue
                        try:
                            data = json.loads(raw)
                            scope = str(data.get("scope") or "")
                            payload = data.get("payload") if isinstance(data.get("payload"), dict) else {}
                            if scope:
                                await callback(scope, payload)
                        except Exception as exc:
                            logger.warning("[OmniGate Cluster] event handler error: %s", exc)
                except asyncio.CancelledError:
                    break
                except Exception as exc:
                    logger.warning("[OmniGate Cluster] Pub/Sub disconnected, retrying in %.1fs: %s", backoff, exc)
                    try:
                        await asyncio.wait_for(self._sub_stop.wait(), timeout=backoff)
                    except asyncio.TimeoutError:
                        backoff = min(15.0, backoff * 2)
                finally:
                    if pubsub is not None:
                        try:
                            await pubsub.unsubscribe(self._EVENT_CHANNEL)
                            await pubsub.aclose()
                        except Exception:
                            pass

        self._sub_task = asyncio.create_task(_listen_loop())

    async def stop_subscriber(self) -> None:
        if self._sub_stop is not None:
            self._sub_stop.set()
        if self._sub_task is not None and not self._sub_task.done():
            self._sub_task.cancel()
            try:
                await self._sub_task
            except asyncio.CancelledError:
                pass
        self._sub_task = None
        self._sub_stop = None

    async def health_check(self) -> tuple[bool, str, dict[str, Any]]:
        try:
            await self._client.ping()
            return (
                True,
                "Redis 分布式协调连接正常（锁 / 共享状态 / Pub/Sub 广播已激活）",
                {"event_channel": self._EVENT_CHANNEL},
            )
        except Exception as exc:
            return False, f"Redis 分布式协调连接失败: {exc}", {}

    async def aclose(self) -> None:
        await self.stop_subscriber()
        if self._owns_client:
            close_fn = getattr(self._client, "aclose", None) or getattr(self._client, "close", None)
            if callable(close_fn):
                res = close_fn()
                if hasattr(res, "__await__"):
                    await res
