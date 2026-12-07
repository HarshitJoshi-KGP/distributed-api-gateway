# Distributed Rate Limiter + API Gateway

![CI](https://github.com/HarshitJoshi-KGP/distributed-api-gateway/actions/workflows/ci.yml/badge.svg)

A FastAPI API gateway that authenticates requests (JWT or API key), enforces **per-user and per-IP rate limits** with five algorithms implemented as **atomic Redis Lua scripts**, reverse-proxies to upstream services, logs every request (including 429s) to PostgreSQL, and exposes Prometheus metrics. Rate limits are consistent across multiple gateway instances because all state lives in Redis and every decision runs inside a single Lua call that uses Redis `TIME`.

## Request pipeline

```
client -> nginx -> gateway (x2 instances)
                     1. request-id + access logging   (outermost, records 429s too)
                     2. rate-limit middleware          (IP first, then user; policy resolved per tier + route)
                     3. auth (JWT / API key) + route handlers
                     4. reverse proxy (httpx, round-robin, health-checked upstreams)
                   Redis    : limiter state, one Lua call per decision
                   Postgres : request log
                   Prometheus + Grafana : metrics and dashboard
```

## Features

| Area | Implementation |
|---|---|
| Algorithms | Fixed window, sliding-window log, sliding-window counter, token bucket, leaky bucket (`lua/*.lua`) |
| Atomicity | each decision is one Lua script; uses Redis `TIME`, so gateway clock skew does not matter |
| Policies | `config/policies.yaml`: per-tier and per-route limits and algorithm, hot reload via admin API |
| Scoping | buckets are keyed by matched policy prefix (not the raw path), so rotating URLs cannot dodge a limit |
| Identity | per-user (JWT `user_id`), per-API-key tier, per-IP; `X-Forwarded-For` trusted only from `TRUSTED_PROXIES` (IPs or CIDRs) |
| Responses | `429` with accurate `Retry-After`, `X-RateLimit-Limit/Remaining/Reset`, request id on every response |
| Resilience | short Redis timeouts, circuit breaker, per-policy `fail_open` / `fail_closed` / `local_memory` |
| Reverse proxy | `/proxy/{upstream}/...` with round-robin across instances and active health checks |
| Admin API | view policies and usage, block/unblock a key, reload config (JWT admin role) |
| Observability | `/metrics` (Prometheus), `/health`, `/ready`, Grafana dashboard in `grafana/` |
| Packaging | Docker Compose (nginx, 2 gateways, Redis, Postgres, local upstream, Prometheus, Grafana), GitHub Actions (ruff + tests with real Redis and Postgres) |

## Quick start

```bash
cp .env.example .env            # Windows: copy .env.example .env
docker compose up --build
```

| Service | URL |
|---|---|
| Gateway (via nginx, load-balanced) | http://localhost:8080 |
| API docs | http://localhost:8080/docs |
| Grafana | http://localhost:3000 (admin / admin) |
| Prometheus | http://localhost:9090 |

```bash
# login (demo users: demo/demopass, alice/alicepass, bob/bobpass = admin)
curl -s -X POST http://localhost:8080/auth/token -H "Content-Type: application/json" \
  -d '{"username":"demo","password":"demopass"}'

# protected call with rate-limit headers
curl -i http://localhost:8080/api/protected -H "Authorization: Bearer $TOKEN"

# API key instead of JWT
curl -i http://localhost:8080/api/protected -H "X-API-Key: demo-key-pro"

# proxy to the local demo upstream
curl -i http://localhost:8080/proxy/upstream/get

# watch a limit trigger (policy for /api/public allows a small burst)
for i in $(seq 1 60); do curl -s -o /dev/null -w "%{http_code} " http://localhost:8080/api/public; done
```

Demo credentials and API keys exist only for local use. Change `SECRET_KEY` and the keys in `config/policies.yaml` before exposing anything.

## Configuration

- `.env` / `.env.example`: secrets, Redis and Postgres URLs, defaults, `REDIS_FALLBACK_MODE`, `TRUSTED_PROXIES`, `UPSTREAMS`.
- `config/policies.yaml`: tiers, route overrides, API keys, per-policy failure mode.
- Admin endpoints: `/admin/policies`, `/admin/reload`, `/admin/block`, `/admin/unblock`, `/admin/usage/{id}`.

## Tests

```bash
docker run -d -p 6379:6379 redis:7        # Redis must be reachable
pip install -r requirements.txt
pytest -q
ruff check .
```

Covered: all algorithms (allow / reject / refill / window behaviour), **concurrency atomicity** (50 parallel requests against a limit of 10 admit exactly 10), a race demonstration (non-atomic read-modify-write over-admits, the Lua version does not), multi-instance sharing of one limit, Redis-down `fail_open` / `fail_closed`, policy resolution and route scoping, trusted-proxy handling, `Retry-After`, limit 0, and the API endpoints.

## Benchmarks

### Algorithm comparison (in-process, real Redis)

```bash
python -m bench.algorithm_benchmark          # writes bench/results.md
```

Boundary-burst accuracy (limit 50 per 2 s; 50 requests sent just before and 50 just after a window edge):

| Algorithm | Admitted of 100 sent | Admitted / limit |
|---|---|---|
| fixed_window | 100 | 2.00x |
| sliding_window (log) | 50 | 1.00x |
| sliding_window_counter | 52 | 1.04x |
| token_bucket | 55 | 1.10x |
| leaky_bucket | 55 | 1.10x |

Fixed windows admit up to 2x the limit across a boundary; the sliding variants and buckets do not. Redis memory per tracked client (20 requests each): about 100 B for fixed window and sliding-window counter, about 150 B for the buckets, and about 1 KB for the sliding-window log (it stores one entry per request).

> Latency and throughput depend on your machine. Run the script and paste the section 2 table from `bench/results.md` here.

### End-to-end load test (k6, through nginx and two gateways)

```bash
docker compose up -d --build
k6 run -e BASE_URL=http://localhost:8080 k6/load_test.js
```

| Scenario | Requests/s | p95 latency | 429 rate |
|---|---|---|---|
| 1 gateway instance | - | - | - |
| 2 gateway instances | - | - | - |

> Fill this table from your k6 summary output, then delete this note. CI does not run k6.

## Project layout

```
app/        main, config, auth, policies, rate_limiter, rate_limit_middleware,
            logging_middleware, proxy, admin, metrics, models, database
lua/        fixed_window, sliding_window, sliding_window_counter, token_bucket, leaky_bucket
config/     policies.yaml
bench/      algorithm_benchmark.py
k6/         load_test.js
grafana/    dashboard.json + provisioning
docker/     nginx.conf, prometheus.yml
tests/      unit, concurrency, multi-instance, failure, API tests
```

## Design notes and known limitations

- **Why Lua:** a read-modify-write in application code races across gateway instances; one Lua call is atomic in Redis.
- **Fail-open vs fail-closed:** fail-open protects availability, fail-closed protects backends; the choice is per policy, and `local_memory` is a conservative middle path.
- **Check order:** the IP limit is checked before the user limit, so a request rejected by the IP limit does not spend a user token. A request rejected by the user limit after passing the IP check does spend one IP token.
- **Hot keys and scale:** one very hot client maps to one Redis key; at larger scale you would shard keys across a Redis Cluster and add a short local deny cache.
- **Not production edge infrastructure:** no TLS termination, no multi-region Redis, and `RateLimitOverride` exists as a table but is not wired into the middleware. Tables are created with `create_all` (no migrations).
- `bcrypt` is pinned to 4.0.1 for compatibility with passlib 1.7.4.

MIT license.
