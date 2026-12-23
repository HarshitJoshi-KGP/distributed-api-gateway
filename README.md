# Distributed Rate Limiter + API Gateway

![CI](https://github.com/HarshitJoshi-KGP/distributed-api-gateway/actions/workflows/ci.yml/badge.svg)
[![Live demo](https://img.shields.io/badge/demo-Streamlit-ff4b4b.svg)](https://appapppy-gsv9xmn2axdihtthgvy3xa.streamlit.app/)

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

## Try the rate limiter in a browser

```bash
pip install -r demo/requirements.txt
streamlit run demo/streamlit_app.py
```

The rate limiter lab sends the same traffic to all five algorithms and shows who lets too much through.
It also fires requests at several gateway instances at once, to compare the Lua script with a plain
read-then-write. It runs this repo's own limiter class and Lua scripts on an in-memory Redis
([fakeredis](https://github.com/cunla/fakeredis-py)), so there is nothing else to install. It covers rate
limiting only, not the proxy, login or logging.

To host it on Streamlit Community Cloud, set the main file to `demo/streamlit_app.py`. No secrets needed.

![Rate limiter lab](docs/dashboard.png)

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

Decision latency and throughput (one Redis, one Python process, Windows laptop with Docker Desktop):

| Algorithm | p50 ms | p95 ms | p99 ms | Sequential ops/s | 50 concurrent workers ops/s |
|---|---|---|---|---|---|
| fixed_window | 0.29 | 0.36 | 0.41 | 3,338 | 9,316 |
| sliding_window | 0.32 | 0.53 | 0.67 | 2,941 | 8,573 |
| sliding_window_counter | 0.30 | 0.38 | 0.53 | 3,193 | 10,359 |
| token_bucket | 0.30 | 0.38 | 0.46 | 3,190 | 9,688 |
| leaky_bucket | 0.36 | 0.49 | 0.61 | 2,716 | 10,077 |

Every decision is a single Redis round trip, so the cost is dominated by that call: p99 stays under 0.7 ms for all five algorithms, and the sliding-window log is the slowest and largest because it stores one entry per request. The full output is in [`bench/results.md`](bench/results.md).

### End-to-end load test (k6 through nginx and two gateway instances)

```bash
docker compose up -d --build
k6 run -e BASE_URL=http://localhost:8080 k6/load_test.js
```

The test ramps from 0 to 50 virtual users over 55 seconds, each looping over `/api/public`, `/api/protected` and a proxied call to the local upstream with 50 to 150 ms of think time. All users share one demo token and one source IP, so the per-user and per-IP limits apply to the whole test and most requests are rate limited by design. Run from the `grafana/k6` container on the same Windows laptop as the stack (Docker Desktop, nginx, two gateways, Redis, Postgres, upstream).

| Metric | Result |
|---|---|
| Requests completed | 12,415 in 55 s (about 225 requests/s average) |
| Errors (anything other than 200 or 429) | 0 (0.00%) |
| Allowed (200) | 943 requests (7.6%), p50 5.2 ms, p95 15.2 ms |
| Rate limited (429) | 11,471 requests (92.4%), p50 2.8 ms, p95 4.9 ms |
| Latency, all requests | p50 2.9 ms, p95 5.7 ms, max 210 ms |
| Thresholds | p95 under 300 ms: passed; error rate under 15%: passed |

The load is not a saturation test: virtual users sleep between requests, so throughput is set by the test profile, not by the gateway's capacity. The point is that limits are enforced consistently across two gateway instances with no errors, and that a rejected request is cheaper than an allowed one (about 2.8 ms versus 5.2 ms median) because it never reaches the upstream. The raw summary is in [`docs/k6_summary.txt`](docs/k6_summary.txt).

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
demo/       Streamlit rate limiter lab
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
