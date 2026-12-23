"""
API-level tests with TestClient.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.config import get_settings


@pytest.fixture(scope="module")
def client():
    from app.main import app
    from app.rate_limiter import get_rate_limiter

    with TestClient(app) as c:
        # Flush Redis so prior test runs / leaked state cannot cause 429s
        import asyncio
        limiter = get_rate_limiter()

        async def _flush():
            await limiter.connect()
            await limiter.flush_test_keys("")
            if limiter._redis:
                async for key in limiter._redis.scan_iter("*"):
                    # only clear rate-limit keys
                    if any(key.startswith(p) for p in ("tb:", "sw:", "fw:", "swc:", "lb:")):
                        await limiter._redis.delete(key)

        try:
            asyncio.get_event_loop().run_until_complete(_flush())
        except Exception:
            pass
        yield c


def test_health(client):
    r = client.get("/health")
    assert r.status_code == 200
    assert r.json()["status"] == "ok"


def test_login_and_protected(client):
    r = client.post("/auth/token", json={"username": "demo", "password": "demopass"})
    assert r.status_code == 200
    token = r.json()["access_token"]
    assert token

    r = client.get("/api/protected", headers={"Authorization": f"Bearer {token}"})
    assert r.status_code == 200
    assert r.json()["user_id"] == "user-demo"


def test_protected_without_token(client):
    r = client.get("/api/protected")
    assert r.status_code == 401


def test_rate_limit_headers_and_429(client, monkeypatch):
    """Force a tiny capacity via the policy store so /api/public hits 429 quickly."""
    from app.policies import ResolvedPolicy, get_policy_store
    from app.rate_limiter import RateLimitAlgorithm

    store = get_policy_store()
    low = ResolvedPolicy(
        name="test:public",
        algorithm=RateLimitAlgorithm.TOKEN_BUCKET,
        limit=3,
        window_seconds=60,
        refill_rate=0.001,
        capacity=3,
        cost=1,
        fail_mode="fail_open",
    )
    monkeypatch.setattr(store, "resolve", lambda tier=None, route=None: low)

    statuses = []
    for _ in range(10):
        r = client.get("/api/public")
        statuses.append(r.status_code)
        if r.status_code == 429:
            assert "X-RateLimit-Limit" in r.headers
            assert "X-RateLimit-Remaining" in r.headers
            assert "Retry-After" in r.headers
            assert "X-Request-Id" in r.headers
            assert int(r.headers["Retry-After"]) >= 1
            assert r.json()["detail"] == "Rate limit exceeded"
            break
    assert 429 in statuses, f"expected a 429, got {statuses}"


def test_proxy_unknown_upstream(client):
    # Use a unique path; fixture flushes Redis so this must not be 429
    r = client.get("/proxy/does-not-exist/foo")
    assert r.status_code == 404, f"expected 404, got {r.status_code}: {r.text}"
    assert "Unknown upstream" in r.json()["detail"]


def test_metrics_endpoint(client):
    client.get("/health")
    r = client.get("/metrics")
    assert r.status_code == 200
    body = r.text
    assert "gateway_requests_total" in body or "python_info" in body


def test_request_id_header(client):
    r = client.get("/health")
    assert "X-Request-Id" in r.headers


def test_proxy_paths_share_route_bucket(client, monkeypatch):
    """All /proxy/... paths must share one bucket for the /proxy/ route policy.

    A client must not dodge the limit by varying the path suffix.
    """
    from app.policies import ResolvedPolicy, get_policy_store
    from app.rate_limiter import RateLimitAlgorithm

    store = get_policy_store()
    # Capacity 5 for the matched /proxy/ policy
    low = ResolvedPolicy(
        name="default:/proxy/",
        algorithm=RateLimitAlgorithm.TOKEN_BUCKET,
        limit=5,
        window_seconds=60,
        refill_rate=0.001,
        capacity=5,
        cost=1,
        fail_mode="fail_open",
        matched_route="/proxy/",
    )
    monkeypatch.setattr(store, "resolve", lambda tier=None, route=None: low)

    statuses = []
    # 60 distinct paths under /proxy/ – must still hit 429 after capacity is spent
    for i in range(60):
        r = client.get(f"/proxy/does-not-exist/path-{i}")
        statuses.append(r.status_code)
        if r.status_code == 429:
            break
    assert 429 in statuses, f"expected 429 under shared /proxy/ scope, got {statuses[:20]}..."
    # First few should be 404 (unknown upstream) not 429
    assert statuses[0] in (404, 429)


def _req(remote, xff=None):
    from starlette.requests import Request

    headers = [(b"x-forwarded-for", xff.encode())] if xff else []
    scope = {"type": "http", "headers": headers, "client": (remote, 12345), "method": "GET", "path": "/"}
    return Request(scope)


def test_client_ip_ignores_xff_from_untrusted_peer(monkeypatch):
    from app.rate_limit_middleware import _resolve_client_ip

    monkeypatch.setattr(get_settings(), "trusted_proxies", "")
    assert _resolve_client_ip(_req("198.51.100.7", "1.2.3.4")) == "198.51.100.7"


def test_client_ip_cidr_trust_and_spoof_resistance(monkeypatch):
    from app.rate_limit_middleware import _resolve_client_ip

    monkeypatch.setattr(get_settings(), "trusted_proxies", "10.0.0.0/8,172.16.0.0/12")
    # proxy 10.1.2.3 appended the real client 203.0.113.9 after a client-supplied fake entry
    assert _resolve_client_ip(_req("10.1.2.3", "6.6.6.6, 203.0.113.9")) == "203.0.113.9"
    # two trusted hops in front of the client
    assert _resolve_client_ip(_req("10.1.2.3", "203.0.113.9, 172.20.0.5")) == "203.0.113.9"
    # no header: fall back to the peer
    assert _resolve_client_ip(_req("10.1.2.3")) == "10.1.2.3"


def test_dead_upstream_fails_fast(client, monkeypatch):
    """A dead upstream must return 502/503 quickly, not hold the request for the 30 s read timeout."""
    import time

    import redis as redis_sync

    from app import proxy

    r_sync = redis_sync.Redis.from_url(get_settings().redis_url)
    for prefix in ("tb:", "sw:", "fw:", "swc:", "lb:"):  # earlier tests may have spent the /proxy/ bucket
        for key in r_sync.scan_iter(f"{prefix}*"):
            r_sync.delete(key)
    monkeypatch.setattr(get_settings(), "upstreams", '{"dead":"http://127.0.0.1:1"}')
    proxy.refresh_upstreams()
    proxy._health.clear()
    start = time.monotonic()
    r = client.get("/proxy/dead/x")
    assert r.status_code in (502, 503)
    assert time.monotonic() - start < 6
    monkeypatch.undo()
    proxy.refresh_upstreams()
    proxy._health.clear()


def test_compose_upstream_script_is_valid_python():
    import pathlib

    src = pathlib.Path("docker/upstream.py").read_text()
    compile(src, "docker/upstream.py", "exec")


@pytest.mark.parametrize("username,password,tier", [("alice", "alicepass", "free"), ("demo", "demopass", "pro")])
def test_login_keeps_the_users_tier(client, username, password, tier):
    """Regression: the middleware dropped the tier, so every JWT user got the free limits."""
    token = client.post("/auth/token", json={"username": username, "password": password}).json()["access_token"]
    me = client.get("/auth/me", headers={"Authorization": f"Bearer {token}"})
    assert me.json()["tier"] == tier


def test_api_key_is_not_stored_in_the_user_id(client):
    me = client.get("/auth/me", headers={"X-API-Key": "demo-key-pro"}).json()
    assert me["tier"] == "pro" and "demo-key-pro" not in me["user_id"]


def test_password_guessing_is_limited(client):
    codes = [client.post("/auth/token", json={"username": "demo", "password": "wrong"}).status_code for _ in range(25)]
    assert 429 in codes
