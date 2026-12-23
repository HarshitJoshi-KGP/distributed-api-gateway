"""Runs the gateway's real RateLimiter and Lua scripts against an in-memory Redis (fakeredis)."""
from __future__ import annotations

import asyncio
import sys
import time
from pathlib import Path

import fakeredis

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.rate_limiter import LUA_DIR, RateLimitAlgorithm, RateLimiter  # noqa: E402

ALGORITHMS = [a.value for a in (
    RateLimitAlgorithm.FIXED_WINDOW, RateLimitAlgorithm.SLIDING_WINDOW, RateLimitAlgorithm.SLIDING_WINDOW_COUNTER,
    RateLimitAlgorithm.TOKEN_BUCKET, RateLimitAlgorithm.LEAKY_BUCKET)]


def make_limiter(server: fakeredis.FakeServer) -> RateLimiter:
    """One gateway instance. Several instances given the same server share all limits."""
    limiter = RateLimiter()
    limiter._redis = fakeredis.FakeAsyncRedis(server=server, decode_responses=True)
    limiter._scripts = {a: limiter._redis.register_script((LUA_DIR / f"{a}.lua").read_text()) for a in ALGORITHMS}
    return limiter


async def _ask(limiter, algorithm, client, limit, window):
    result = await limiter.check(client, algorithm=RateLimitAlgorithm(algorithm), limit=limit, window_seconds=window,
                                 capacity=limit, refill_rate=limit / window, fail_mode="fail_closed")
    if result.fallback_used:
        raise RuntimeError("The in-memory Redis failed, so this result would not come from the Lua script.")
    return result.allowed


async def replay(offsets: list[float], limit: int, window: int) -> list[dict]:
    """Send the same schedule to every algorithm. Offsets are seconds after a window boundary."""
    limiter = make_limiter(fakeredis.FakeServer())
    now = time.time()
    start = (now // window + 1) * window
    rows = []
    for offset in sorted(offsets):
        await asyncio.sleep(max(0.0, start + offset - time.time()))
        for algorithm in ALGORITHMS:
            rows.append({"second": offset, "algorithm": algorithm,
                         "allowed": await _ask(limiter, algorithm, "visitor", limit, window)})
    return rows


async def race(requests: int, limit: int, instances: int) -> dict:
    """Send every request at once, spread over several gateway instances."""
    server = fakeredis.FakeServer()
    gateways = [make_limiter(server) for _ in range(instances)]
    allowed = await asyncio.gather(*(
        _ask(gateways[i % instances], "token_bucket", "visitor", limit, 3600) for i in range(requests)))

    async def naive(i):
        """What the Lua script prevents: read, decide in the app, then write."""
        redis = gateways[i % instances]._redis
        count = int(await redis.get("naive") or 0)
        await asyncio.sleep(0)  # the network gap in which another instance reads the same count
        if count < limit:
            await redis.set("naive", count + 1)
            return True
        return False

    return {"lua": sum(allowed), "naive": sum(await asyncio.gather(*(naive(i) for i in range(requests))))}


def peak_in_any_window(times: list[float], window: float) -> int:
    """Most admitted requests inside any window-long stretch."""
    times = sorted(times)
    best = left = 0
    for right, t in enumerate(times):
        while t - times[left] >= window:
            left += 1
        best = max(best, right - left + 1)
    return best
