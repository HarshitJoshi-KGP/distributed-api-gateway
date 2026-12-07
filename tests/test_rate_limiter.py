"""
Tests for the rate limiter.

Requires a running Redis (docker compose up redis -d).
"""

from __future__ import annotations

import asyncio
import time

import pytest
import redis.asyncio as aioredis

from app.config import get_settings
from app.rate_limiter import RateLimitAlgorithm, RateLimiter


@pytest.fixture(scope="module")
def event_loop():
    loop = asyncio.new_event_loop()
    yield loop
    loop.close()


@pytest.fixture(scope="module")
async def redis_available():
    settings = get_settings()
    client = aioredis.from_url(settings.redis_url, decode_responses=True)
    try:
        await client.ping()
        yield True
    except Exception:
        pytest.skip("Redis is not available")
    finally:
        await client.aclose()


@pytest.fixture
async def limiter(redis_available):
    lim = RateLimiter()
    await lim.connect()
    # Flush all test-related keys so state never leaks between tests
    await lim.flush_test_keys("test:")
    # Also clear IP / user keys that API tests may have created
    if lim._redis:
        for pattern in ("tb:ip:*", "sw:ip:*", "tb:user:*", "sw:user:*", "fw:*", "swc:*", "lb:*"):
            async for key in lim._redis.scan_iter(pattern):
                await lim._redis.delete(key)
    yield lim
    await lim.flush_test_keys("test:")
    await lim.close()


@pytest.mark.asyncio
async def test_token_bucket_allows_within_capacity(limiter):
    r = await limiter.check(
        "test:tb1",
        algorithm=RateLimitAlgorithm.TOKEN_BUCKET,
        capacity=5,
        refill_rate=1.0,
    )
    assert r.allowed is True
    assert r.remaining == 4
    assert r.fallback_used is False


@pytest.mark.asyncio
async def test_token_bucket_rejects_when_empty(limiter):
    key = "test:tb2"
    for _ in range(5):
        r = await limiter.check(
            key, algorithm=RateLimitAlgorithm.TOKEN_BUCKET, capacity=5, refill_rate=0.001
        )
        assert r.allowed is True

    r = await limiter.check(
        key, algorithm=RateLimitAlgorithm.TOKEN_BUCKET, capacity=5, refill_rate=0.001
    )
    assert r.allowed is False
    assert r.remaining == 0
    assert r.retry_after >= 1


@pytest.mark.asyncio
async def test_token_bucket_refill(limiter):
    key = "test:tb_refill"
    for _ in range(3):
        await limiter.check(
            key, algorithm=RateLimitAlgorithm.TOKEN_BUCKET, capacity=3, refill_rate=10.0
        )
    r = await limiter.check(
        key, algorithm=RateLimitAlgorithm.TOKEN_BUCKET, capacity=3, refill_rate=10.0
    )
    assert r.allowed is False

    await asyncio.sleep(0.4)
    r = await limiter.check(
        key, algorithm=RateLimitAlgorithm.TOKEN_BUCKET, capacity=3, refill_rate=10.0
    )
    assert r.allowed is True


@pytest.mark.asyncio
async def test_sliding_window_basic(limiter):
    key = "test:sw1"
    for i in range(3):
        r = await limiter.check(
            key,
            algorithm=RateLimitAlgorithm.SLIDING_WINDOW,
            limit=3,
            window_seconds=30,
        )
        assert r.allowed is True, f"request {i}"

    r = await limiter.check(
        key,
        algorithm=RateLimitAlgorithm.SLIDING_WINDOW,
        limit=3,
        window_seconds=30,
    )
    assert r.allowed is False
    assert r.retry_after >= 1


@pytest.mark.asyncio
async def test_fixed_window(limiter):
    key = "test:fw1"
    for _ in range(3):
        r = await limiter.check(
            key, algorithm=RateLimitAlgorithm.FIXED_WINDOW, limit=3, window_seconds=60
        )
        assert r.allowed is True
    r = await limiter.check(
        key, algorithm=RateLimitAlgorithm.FIXED_WINDOW, limit=3, window_seconds=60
    )
    assert r.allowed is False
    assert r.retry_after >= 1


@pytest.mark.asyncio
async def test_leaky_bucket(limiter):
    key = "test:lb1"
    for _ in range(3):
        r = await limiter.check(
            key,
            algorithm=RateLimitAlgorithm.LEAKY_BUCKET,
            capacity=3,
            refill_rate=0.001,
        )
        assert r.allowed is True
    r = await limiter.check(
        key, algorithm=RateLimitAlgorithm.LEAKY_BUCKET, capacity=3, refill_rate=0.001
    )
    assert r.allowed is False


@pytest.mark.asyncio
async def test_limit_zero_denies(limiter):
    """limit=0 must deny, not fall through to the default of 100."""
    r = await limiter.check(
        "test:zero",
        algorithm=RateLimitAlgorithm.SLIDING_WINDOW,
        limit=0,
        window_seconds=60,
    )
    assert r.allowed is False
    assert r.limit == 0


@pytest.mark.asyncio
async def test_concurrency_atomicity(limiter):
    """50 parallel requests against capacity=10 must allow exactly 10."""
    key = "test:concurrent"
    capacity = 10

    async def one_request():
        return await limiter.check(
            key,
            algorithm=RateLimitAlgorithm.TOKEN_BUCKET,
            capacity=capacity,
            refill_rate=0.0001,
        )

    results = await asyncio.gather(*[one_request() for _ in range(50)])
    allowed = sum(1 for r in results if r.allowed)
    assert allowed == capacity, f"expected exactly {capacity} allowed, got {allowed}"


@pytest.mark.asyncio
async def test_race_non_atomic_vs_lua(limiter):
    """
    Prove the race: naive GET-then-SET over-admits under concurrency,
    while the Lua script does not.
    """
    if not limiter._redis:
        pytest.skip("Redis required")

    capacity = 10
    key = "test:race_naive"
    await limiter._redis.delete(key)

    async def naive_check() -> bool:
        # Classic race: read, decide, write – not atomic across clients
        val = await limiter._redis.get(key)
        current = int(val) if val else 0
        if current < capacity:
            await limiter._redis.set(key, current + 1)
            return True
        return False

    naive_results = await asyncio.gather(*[naive_check() for _ in range(50)])
    naive_allowed = sum(1 for x in naive_results if x)

    # Lua path
    lua_key = "test:race_lua"
    async def lua_check():
        return await limiter.check(
            lua_key,
            algorithm=RateLimitAlgorithm.TOKEN_BUCKET,
            capacity=capacity,
            refill_rate=0.0001,
        )

    lua_results = await asyncio.gather(*[lua_check() for _ in range(50)])
    lua_allowed = sum(1 for r in lua_results if r.allowed)

    # Naive almost always over-admits under concurrency
    assert naive_allowed > capacity, (
        f"expected naive path to over-admit, got {naive_allowed}"
    )
    assert lua_allowed == capacity, (
        f"Lua must enforce exact limit, got {lua_allowed}"
    )


@pytest.mark.asyncio
async def test_redis_down_fallback_fail_open(limiter):
    limiter._circuit_open_until = time.monotonic() + 60
    limiter.settings.redis_fallback_mode = "fail_open"

    r = await limiter.check("test:fallback", capacity=5)
    assert r.allowed is True
    assert r.fallback_used is True


@pytest.mark.asyncio
async def test_redis_down_fallback_fail_closed(limiter):
    limiter._circuit_open_until = time.monotonic() + 60
    limiter.settings.redis_fallback_mode = "fail_closed"

    r = await limiter.check("test:fallback_closed", capacity=5, fail_mode="fail_closed")
    assert r.allowed is False
    assert r.fallback_used is True


@pytest.mark.asyncio
async def test_independent_identifiers(limiter):
    r1 = await limiter.check("test:userA", capacity=2, refill_rate=0.001)
    r2 = await limiter.check("test:userB", capacity=2, refill_rate=0.001)
    assert r1.allowed and r2.allowed
    assert r1.remaining == 1
    assert r2.remaining == 1


@pytest.mark.asyncio
async def test_multi_instance_shared_limit(limiter):
    """
    Two logical 'gateway' clients sharing one Redis must enforce a single limit.
    Simulates multi-instance by using the same limiter (shared Redis).
    """
    key = "test:multi_instance"
    capacity = 15

    async def client_burst(n: int):
        allowed = 0
        for _ in range(n):
            r = await limiter.check(
                key,
                algorithm=RateLimitAlgorithm.TOKEN_BUCKET,
                capacity=capacity,
                refill_rate=0.0001,
            )
            if r.allowed:
                allowed += 1
        return allowed

    # Two concurrent "instances" each try 20 requests
    a, b = await asyncio.gather(client_burst(20), client_burst(20))
    total = a + b
    assert total == capacity, f"shared limit must be exact, got {total}"



def test_policy_scope_is_prefix():
    """Matched route must be the YAML prefix, not the full request path."""
    from app.policies import PolicyStore
    store = PolicyStore()
    store.raw = {
        "defaults": {"algorithm": "token_bucket", "limit": 100, "capacity": 100},
        "routes": {
            "/proxy/": {"limit": 50, "capacity": 50},
            "/api/public": {"limit": 30, "capacity": 30},
        },
    }
    p1 = store.resolve(route="/proxy/httpbin/a")
    p2 = store.resolve(route="/proxy/httpbin/b")
    p3 = store.resolve(route="/api/public")
    assert p1.matched_route == "/proxy/"
    assert p2.matched_route == "/proxy/"
    assert p1.name == p2.name == "default:/proxy/"
    assert p3.matched_route == "/api/public"
    assert p3.name != p1.name


@pytest.mark.asyncio
async def test_sliding_window_counter(limiter):
    key = "test:swc1"
    for _ in range(4):
        r = await limiter.check(
            key, algorithm=RateLimitAlgorithm.SLIDING_WINDOW_COUNTER, limit=4, window_seconds=60
        )
        assert r.allowed is True
    r = await limiter.check(
        key, algorithm=RateLimitAlgorithm.SLIDING_WINDOW_COUNTER, limit=4, window_seconds=60
    )
    assert r.allowed is False
    assert r.retry_after >= 1


@pytest.mark.asyncio
async def test_token_bucket_retry_after_reflects_refill(limiter):
    key = "test:retry1"
    assert (await limiter.check(key, capacity=1, refill_rate=0.5)).allowed is True
    r = await limiter.check(key, capacity=1, refill_rate=0.5)
    assert r.allowed is False
    # one token refills in 1 / 0.5 = 2 s, so Retry-After must be about 2, not a constant 1
    assert 1 <= r.retry_after <= 3
