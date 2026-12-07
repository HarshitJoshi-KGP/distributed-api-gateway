"""In-process benchmark of the five rate-limiting algorithms against a real Redis.

Measures, per algorithm:
  1. Boundary-burst accuracy  - how many requests are admitted across a window edge
  2. Decision latency / throughput - sequential and concurrent
  3. Redis memory per tracked client

Usage (Redis must be running):
    python -m bench.algorithm_benchmark
    python -m bench.algorithm_benchmark --redis-url redis://localhost:6379/0 --out bench/results.md

All keys are namespaced under a unique scope and deleted afterwards, so it is safe to
run against a shared Redis database.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import statistics
import time
import uuid

from app.rate_limiter import RateLimitAlgorithm, RateLimiter

ALGOS = [
    RateLimitAlgorithm.FIXED_WINDOW,
    RateLimitAlgorithm.SLIDING_WINDOW,
    RateLimitAlgorithm.SLIDING_WINDOW_COUNTER,
    RateLimitAlgorithm.TOKEN_BUCKET,
    RateLimitAlgorithm.LEAKY_BUCKET,
]


def pct(values, p):
    s = sorted(values)
    return s[min(len(s) - 1, int(len(s) * p / 100))]


async def decide(limiter, algo, ident, scope, limit, window):
    """Run one decision with parameters chosen so every algorithm targets `limit` per `window`."""
    return await limiter.check(
        ident,
        algorithm=algo,
        limit=limit,
        window_seconds=window,
        capacity=limit,
        refill_rate=limit / window,
        scope=scope,
    )


async def sleep_until_phase(window: int, phase_in_window: float):
    """Sleep until (time % window) == phase_in_window seconds."""
    now = time.time()
    target = (now // window) * window + phase_in_window
    if target <= now:
        target += window
    await asyncio.sleep(target - now)


async def boundary_burst(limiter, scope, limit=50, window=2):
    """Send `limit` requests just before a window boundary and `limit` just after.

    An ideal limiter admits about `limit` (plus a small legitimate refill). A fixed
    window counter admits up to 2 x limit.
    """
    rows = []
    for algo in ALGOS:
        ident = f"burst-{algo.value}"
        await sleep_until_phase(window, window - 0.15)  # 150 ms before the boundary
        admitted = 0
        for _ in range(limit):
            admitted += (await decide(limiter, algo, ident, scope, limit, window)).allowed
        await sleep_until_phase(window, 0.05)  # 50 ms after the boundary
        for _ in range(limit):
            admitted += (await decide(limiter, algo, ident, scope, limit, window)).allowed
        rows.append((algo.value, admitted, admitted / limit))
    return rows


async def latency_throughput(limiter, scope, n=3000, workers=50, per_worker=100):
    rows = []
    big = 10**9  # effectively never limited, so we measure the allowed path
    for algo in ALGOS:
        lat = []
        t0 = time.perf_counter()
        for i in range(n):
            s = time.perf_counter()
            await decide(limiter, algo, f"seq-{algo.value}-{i % 100}", scope, big, 60)
            lat.append((time.perf_counter() - s) * 1000)
        seq_ops = n / (time.perf_counter() - t0)

        async def worker(w, algo=algo):
            for i in range(per_worker):
                await decide(limiter, algo, f"con-{algo.value}-{w}-{i % 10}", scope, big, 60)

        t0 = time.perf_counter()
        await asyncio.gather(*(worker(w) for w in range(workers)))
        con_ops = workers * per_worker / (time.perf_counter() - t0)
        rows.append(
            (algo.value, statistics.median(lat), pct(lat, 95), pct(lat, 99), seq_ops, con_ops)
        )
    return rows


async def memory_per_key(limiter, scope, clients=2000, requests_each=20):
    r = limiter._redis
    rows = []
    for algo in ALGOS:
        for c in range(clients):
            for _ in range(requests_each):
                await decide(limiter, algo, f"mem-{algo.value}-{c}", scope, 10**6, 600)
        sizes = []
        keys = 0
        async for key in r.scan_iter(match=f"*{scope}:mem-{algo.value}-*", count=1000):
            keys += 1
            usage = await r.memory_usage(key)
            if usage:
                sizes.append(usage)
        per_client = sum(sizes) / clients if sizes else 0
        rows.append((algo.value, keys, statistics.mean(sizes) if sizes else 0, per_client))
    return rows


async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--redis-url", default=os.getenv("REDIS_URL", "redis://localhost:6379/0"))
    ap.add_argument("--out", default="bench/results.md")
    args = ap.parse_args()
    os.environ["REDIS_URL"] = args.redis_url

    limiter = RateLimiter()
    await limiter.connect()
    scope = f"bench{uuid.uuid4().hex[:8]}"
    out = [f"# Rate limiter algorithm benchmark\n\nRedis: `{args.redis_url}`\n"]
    try:
        print("1/3 boundary burst (takes ~15 s)...")
        b = await boundary_burst(limiter, scope)
        out += [
            "## 1. Boundary burst (limit 50 per 2 s; 50 requests just before and 50 just after a window edge)\n",
            "| Algorithm | Admitted of 100 sent | Admitted / limit |",
            "|---|---|---|",
            *[f"| {n} | {a} | {x:.2f}x |" for n, a, x in b],
            "\nIdeal is about 1.0x (plus a small legitimate refill for the bucket algorithms).\n",
        ]
        print("2/3 latency and throughput...")
        lt = await latency_throughput(limiter, scope)
        out += [
            "## 2. Decision latency and throughput (single Redis, one Python process)\n",
            "| Algorithm | p50 ms | p95 ms | p99 ms | Sequential ops/s | 50 concurrent workers ops/s |",
            "|---|---|---|---|---|---|",
            *[f"| {n} | {a:.2f} | {b_:.2f} | {c:.2f} | {d:,.0f} | {e:,.0f} |" for n, a, b_, c, d, e in lt],
            "",
        ]
        print("3/3 memory per client...")
        mem = await memory_per_key(limiter, scope)
        out += [
            "## 3. Redis memory per client (2,000 clients, 20 requests each)\n",
            "| Algorithm | Keys created | Avg bytes per key | Bytes per client |",
            "|---|---|---|---|",
            *[f"| {n} | {k:,} | {a:,.0f} | {c:,.0f} |" for n, k, a, c in mem],
            "",
        ]
    finally:
        r = limiter._redis
        if r is not None:
            async for key in r.scan_iter(match=f"*{scope}:*", count=1000):
                await r.delete(key)
        await limiter.close()

    text = "\n".join(out)
    print(text)
    os.makedirs(os.path.dirname(args.out) or ".", exist_ok=True)
    with open(args.out, "w", encoding="utf-8") as f:
        f.write(text)
    print(f"\nWrote {args.out}")


if __name__ == "__main__":
    asyncio.run(main())
