"""
Async distributed rate limiter backed by Redis Lua scripts.

- Uses redis.asyncio
- Lua scripts call redis.call('TIME') → no app-server clock skew
- Short timeouts + circuit-breaker behaviour
- Algorithms: token_bucket, sliding_window (log), fixed_window,
  sliding_window_counter, leaky_bucket
- In-memory fallback when Redis is down (optional)
"""

from __future__ import annotations

import logging
import time
import uuid
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Dict, Optional, Tuple

try:
    import redis.asyncio as aioredis
    from redis.exceptions import RedisError
except ImportError:  # allow importing enums/policies without redis installed
    aioredis = None  # type: ignore

    class RedisError(Exception):  # type: ignore
        pass

from app.config import get_settings

logger = logging.getLogger(__name__)
LUA_DIR = Path(__file__).resolve().parent.parent / "lua"


class RateLimitAlgorithm(str, Enum):
    TOKEN_BUCKET = "token_bucket"
    SLIDING_WINDOW = "sliding_window"          # log-based exact
    FIXED_WINDOW = "fixed_window"
    SLIDING_WINDOW_COUNTER = "sliding_window_counter"
    LEAKY_BUCKET = "leaky_bucket"


@dataclass
class RateLimitResult:
    allowed: bool
    remaining: int
    limit: int
    algorithm: str
    key: str
    retry_after: int = 0
    fallback_used: bool = False


@dataclass
class _LocalBucket:
    tokens: float
    last: float
    capacity: int
    rate: float


class RateLimiter:
    def __init__(self) -> None:
        settings = get_settings()
        self.settings = settings
        self._redis: Optional[aioredis.Redis] = None
        self._scripts: Dict[str, object] = {}
        self._circuit_open_until: float = 0.0
        # Simple process-local fallback for fail-open / memory path
        self._local: Dict[str, _LocalBucket] = {}

    async def connect(self) -> None:
        if self._redis is not None:
            return
        if aioredis is None:
            logger.warning("redis package not installed – fallback mode only")
            self._circuit_open_until = time.monotonic() + 3600
            return
        self._redis = aioredis.from_url(
            self.settings.redis_url,
            decode_responses=True,
            socket_connect_timeout=self.settings.redis_connect_timeout,
            socket_timeout=self.settings.redis_socket_timeout,
        )
        try:
            mapping = {
                "token_bucket": "token_bucket.lua",
                "sliding_window": "sliding_window.lua",
                "fixed_window": "fixed_window.lua",
                "sliding_window_counter": "sliding_window_counter.lua",
                "leaky_bucket": "leaky_bucket.lua",
            }
            for name, filename in mapping.items():
                src = (LUA_DIR / filename).read_text()
                self._scripts[name] = self._redis.register_script(src)
            await self._redis.ping()
            logger.info("Redis connected and Lua scripts registered")
        except Exception as e:
            logger.warning("Redis init failed: %s", e)
            self._circuit_open_until = time.monotonic() + 5.0

    async def close(self) -> None:
        if self._redis:
            await self._redis.aclose()
            self._redis = None

    def _circuit_open(self) -> bool:
        return time.monotonic() < self._circuit_open_until

    def _trip_circuit(self, seconds: float = 3.0) -> None:
        self._circuit_open_until = time.monotonic() + seconds
        logger.warning("Redis circuit opened for %.1fs", seconds)

    # ---- helpers that correctly treat limit=0 ----
    @staticmethod
    def _or_default(value: Optional[int | float], default: int | float) -> int | float:
        """Use `is None` so that an explicit 0 is preserved."""
        return default if value is None else value

    async def _run(
        self, script_name: str, keys: list, args: list
    ) -> Tuple[bool, int, int, int]:
        script = self._scripts[script_name]
        result = await script(keys=keys, args=args)
        allowed = bool(int(result[0]))
        remaining = int(result[1])
        lim = int(result[2])
        retry_after = int(result[3]) if len(result) > 3 else 0
        return allowed, remaining, lim, retry_after

    async def check(
        self,
        identifier: str,
        algorithm: RateLimitAlgorithm = RateLimitAlgorithm.TOKEN_BUCKET,
        limit: Optional[int] = None,
        window_seconds: Optional[int] = None,
        capacity: Optional[int] = None,
        refill_rate: Optional[float] = None,
        fail_mode: Optional[str] = None,
        scope: Optional[str] = None,
    ) -> RateLimitResult:
        settings = self.settings
        # IMPORTANT: use is None so limit=0 is not replaced by the default
        limit_v = int(self._or_default(limit, settings.default_rate_limit))
        window_v = int(self._or_default(window_seconds, settings.default_rate_window_seconds))
        capacity_v = int(self._or_default(capacity, settings.token_bucket_capacity))
        refill_v = float(self._or_default(refill_rate, settings.token_bucket_refill_rate))
        mode = (fail_mode or settings.redis_fallback_mode).lower()
        # Scope (route/policy name) isolates buckets so different routes
        # with different capacities do not share one counter per client.
        scoped_id = f"{scope}:{identifier}" if scope else identifier

        # Explicit limit of 0 means "deny everything"
        if limit_v == 0 and algorithm in (
            RateLimitAlgorithm.FIXED_WINDOW,
            RateLimitAlgorithm.SLIDING_WINDOW,
            RateLimitAlgorithm.SLIDING_WINDOW_COUNTER,
        ):
            return RateLimitResult(
                allowed=False,
                remaining=0,
                limit=0,
                algorithm=algorithm.value,
                key=f"{algorithm.value}:{identifier}",
                retry_after=window_v,
            )

        if self._circuit_open() or self._redis is None:
            return self._fallback(scoped_id, limit_v, algorithm, mode)

        key = identifier
        try:
            if algorithm == RateLimitAlgorithm.TOKEN_BUCKET:
                key = f"tb:{scoped_id}"
                allowed, remaining, lim, retry = await self._run(
                    "token_bucket", [key], [capacity_v, refill_v, 1]
                )
            elif algorithm == RateLimitAlgorithm.SLIDING_WINDOW:
                key = f"sw:{scoped_id}"
                request_id = f"{time.time_ns()}:{uuid.uuid4().hex[:8]}"
                allowed, remaining, lim, retry = await self._run(
                    "sliding_window", [key], [window_v * 1000, limit_v, request_id]
                )
            elif algorithm == RateLimitAlgorithm.FIXED_WINDOW:
                window_id = int(time.time()) // window_v
                key = f"fw:{scoped_id}:{window_id}"
                allowed, remaining, lim, retry = await self._run(
                    "fixed_window", [key], [limit_v, window_v]
                )
            elif algorithm == RateLimitAlgorithm.SLIDING_WINDOW_COUNTER:
                now = time.time()
                cur_id = int(now) // window_v
                keys = [f"swc:{scoped_id}:{cur_id}", f"swc:{scoped_id}:{cur_id - 1}"]
                allowed, remaining, lim, retry = await self._run(
                    "sliding_window_counter", keys, [limit_v, window_v, now]
                )
            elif algorithm == RateLimitAlgorithm.LEAKY_BUCKET:
                key = f"lb:{scoped_id}"
                allowed, remaining, lim, retry = await self._run(
                    "leaky_bucket", [key], [capacity_v, refill_v, 1]
                )
            else:
                raise ValueError(f"Unknown algorithm: {algorithm}")

            return RateLimitResult(
                allowed=allowed,
                remaining=remaining,
                limit=lim,
                algorithm=algorithm.value,
                key=key,
                retry_after=retry,
                fallback_used=False,
            )
        except RedisError as e:
            logger.error("Redis rate-limit error: %s", e)
            self._trip_circuit()
            return self._fallback(scoped_id, limit_v, algorithm, mode)

    def _fallback(
        self,
        identifier: str,
        limit: int,
        algorithm: RateLimitAlgorithm,
        mode: str,
    ) -> RateLimitResult:
        if mode == "fail_closed":
            return RateLimitResult(
                allowed=False,
                remaining=0,
                limit=limit,
                algorithm=algorithm.value,
                key=f"fallback:{identifier}",
                retry_after=1,
                fallback_used=True,
            )
        if mode == "local_memory":
            # Conservative in-process token bucket
            now = time.monotonic()
            bucket = self._local.get(identifier)
            if bucket is None:
                bucket = _LocalBucket(
                    tokens=float(limit), last=now, capacity=limit, rate=max(limit / 60.0, 0.1)
                )
                self._local[identifier] = bucket
            elapsed = max(0.0, now - bucket.last)
            bucket.tokens = min(bucket.capacity, bucket.tokens + elapsed * bucket.rate)
            bucket.last = now
            if bucket.tokens >= 1:
                bucket.tokens -= 1
                return RateLimitResult(
                    allowed=True,
                    remaining=int(bucket.tokens),
                    limit=limit,
                    algorithm=algorithm.value,
                    key=f"local:{identifier}",
                    fallback_used=True,
                )
            return RateLimitResult(
                allowed=False,
                remaining=0,
                limit=limit,
                algorithm=algorithm.value,
                key=f"local:{identifier}",
                retry_after=1,
                fallback_used=True,
            )
        # default: fail_open
        return RateLimitResult(
            allowed=True,
            remaining=limit,
            limit=limit,
            algorithm=algorithm.value,
            key=f"fallback:{identifier}",
            fallback_used=True,
        )

    async def health(self) -> bool:
        if self._circuit_open() or self._redis is None:
            return False
        try:
            return bool(await self._redis.ping())
        except RedisError:
            self._trip_circuit()
            return False

    async def flush_test_keys(self, prefix: str = "test:") -> None:
        """Helper for tests – delete keys matching common test prefixes."""
        if not self._redis:
            return
        for pattern in (
            f"tb:{prefix}*",
            f"sw:{prefix}*",
            f"fw:{prefix}*",
            f"swc:{prefix}*",
            f"lb:{prefix}*",
            "tb:ip:*",
            "sw:ip:*",
            "tb:user:*",
            "sw:user:*",
        ):
            async for key in self._redis.scan_iter(pattern):
                await self._redis.delete(key)


_limiter: Optional[RateLimiter] = None


def get_rate_limiter() -> RateLimiter:
    global _limiter
    if _limiter is None:
        _limiter = RateLimiter()
    return _limiter
