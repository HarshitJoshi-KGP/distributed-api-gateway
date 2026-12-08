# Rate limiter algorithm benchmark

Redis: `redis://localhost:6379/0`

## 1. Boundary burst (limit 50 per 2 s; 50 requests just before and 50 just after a window edge)

| Algorithm | Admitted of 100 sent | Admitted / limit |
|---|---|---|
| fixed_window | 100 | 2.00x |
| sliding_window | 50 | 1.00x |
| sliding_window_counter | 52 | 1.04x |
| token_bucket | 55 | 1.10x |
| leaky_bucket | 55 | 1.10x |

Ideal is about 1.0x (plus a small legitimate refill for the bucket algorithms).

## 2. Decision latency and throughput (single Redis, one Python process)

| Algorithm | p50 ms | p95 ms | p99 ms | Sequential ops/s | 50 concurrent workers ops/s |
|---|---|---|---|---|---|
| fixed_window | 0.29 | 0.36 | 0.41 | 3,338 | 9,316 |
| sliding_window | 0.32 | 0.53 | 0.67 | 2,941 | 8,573 |
| sliding_window_counter | 0.30 | 0.38 | 0.53 | 3,193 | 10,359 |
| token_bucket | 0.30 | 0.38 | 0.46 | 3,190 | 9,688 |
| leaky_bucket | 0.36 | 0.49 | 0.61 | 2,716 | 10,077 |

## 3. Redis memory per client (2,000 clients, 20 requests each)

| Algorithm | Keys created | Avg bytes per key | Bytes per client |
|---|---|---|---|
| fixed_window | 2,000 | 96 | 96 |
| sliding_window | 2,000 | 984 | 984 |
| sliding_window_counter | 2,000 | 104 | 104 |
| token_bucket | 2,000 | 152 | 152 |
| leaky_bucket | 2,000 | 147 | 147 |
