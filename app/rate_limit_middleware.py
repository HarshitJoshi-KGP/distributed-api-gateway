"""
Rate-limit middleware.

- Resolves client IP safely (exact IPs + CIDR ranges in TRUSTED_PROXIES)
- Checks per-IP limit FIRST, then per-user – so a rejected IP never spends a user token
- Returns real Retry-After from Lua scripts
- Adds X-RateLimit-* and X-Request-Id on every response
"""

from __future__ import annotations

import ipaddress
import logging
import time
import uuid
from typing import Callable, List, Optional, Union

from fastapi import Request, Response
from fastapi.responses import JSONResponse
from jose import JWTError, jwt
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.types import ASGIApp

from app.auth import User
from app.config import get_settings
from app.metrics import RATE_LIMITED, REQUEST_COUNT, REQUEST_LATENCY
from app.rate_limiter import RateLimitAlgorithm, RateLimitResult, get_rate_limiter

logger = logging.getLogger(__name__)

EXEMPT_PATHS = {
    "/health",
    "/ready",
    "/metrics",
    "/docs",
    "/openapi.json",
    "/redoc",
}


def _parse_trusted(raw: List[str]) -> List[Union[ipaddress.IPv4Address, ipaddress.IPv6Address, ipaddress.IPv4Network, ipaddress.IPv6Network]]:
    out: list = []
    for item in raw:
        item = item.strip()
        if not item:
            continue
        try:
            if "/" in item:
                out.append(ipaddress.ip_network(item, strict=False))
            else:
                out.append(ipaddress.ip_address(item))
        except ValueError:
            logger.warning("Ignoring invalid trusted proxy entry: %s", item)
    return out


def _is_trusted(remote: str, trusted: list) -> bool:
    if not trusted:
        return False
    try:
        addr = ipaddress.ip_address(remote)
    except ValueError:
        return remote in {str(t) for t in trusted if not hasattr(t, "network_address")}
    for t in trusted:
        if isinstance(t, (ipaddress.IPv4Network, ipaddress.IPv6Network)):
            if addr in t:
                return True
        else:
            if addr == t:
                return True
    return False


def _resolve_client_ip(request: Request) -> str:
    settings = get_settings()
    remote = request.client.host if request.client else "unknown"
    trusted = _parse_trusted(settings.trusted_proxy_list())

    if not _is_trusted(remote, trusted):
        return remote

    forwarded = request.headers.get("x-forwarded-for")
    if not forwarded:
        return remote
    # Walk the chain from the right (closest hop) and skip trusted proxies. The first
    # untrusted address is the real client. Taking the leftmost entry would let a client
    # spoof its IP by sending its own X-Forwarded-For header (proxies append, not replace).
    hops = [h.strip() for h in forwarded.split(",") if h.strip()]
    for hop in reversed(hops):
        if not _is_trusted(hop, trusted):
            return hop
    return hops[0] if hops else remote


def _extract_user(request: Request) -> Optional[User]:
    # Prefer already-decoded user from a previous middleware / dependency
    existing = getattr(request.state, "user", None)
    if existing is not None:
        return existing

    auth_header = request.headers.get("authorization")
    if not auth_header or not auth_header.lower().startswith("bearer "):
        return None
    token = auth_header.split(" ", 1)[1]
    settings = get_settings()
    try:
        payload = jwt.decode(token, settings.secret_key, algorithms=[settings.algorithm])
        user = User(
            username=payload.get("sub", ""),
            user_id=payload.get("user_id", ""),
            role=payload.get("role", "user"),
            tier=payload.get("tier", "free"),
        )
        request.state.user = user  # cache for downstream dependencies
        return user
    except JWTError:
        return None


def _endpoint_label(path: str) -> str:
    if path.startswith("/proxy/"):
        return "/proxy/{upstream}"
    if path.startswith("/api/"):
        return path
    return path


class RateLimitMiddleware(BaseHTTPMiddleware):
    def __init__(self, app: ASGIApp):
        super().__init__(app)
        self.limiter = get_rate_limiter()

    async def dispatch(self, request: Request, call_next: Callable) -> Response:
        start = time.perf_counter()
        path = request.url.path
        method = request.method
        request_id = request.headers.get("x-request-id") or str(uuid.uuid4())
        request.state.request_id = request_id

        if path in EXEMPT_PATHS:
            response = await call_next(request)
            response.headers["X-Request-Id"] = request_id
            REQUEST_COUNT.labels(
                method=method, endpoint=_endpoint_label(path), status=str(response.status_code)
            ).inc()
            REQUEST_LATENCY.labels(method=method, endpoint=_endpoint_label(path)).observe(
                time.perf_counter() - start
            )
            return response

        settings = get_settings()
        try:
            algorithm = RateLimitAlgorithm(settings.default_algorithm)
        except ValueError:
            algorithm = RateLimitAlgorithm.TOKEN_BUCKET

        # Also accept API key in middleware (sets request.state.user)
        api_key = request.headers.get("x-api-key")
        if api_key and not _extract_user(request):
            try:
                from app.auth import user_from_api_key
                api_user = user_from_api_key(api_key)
                if api_user:
                    request.state.user = api_user
            except Exception:
                pass

        user = _extract_user(request)
        client_ip = _resolve_client_ip(request)
        request.state.client_ip = client_ip
        if user:
            request.state.user_id = user.user_id

        # Resolve per-tier / per-route policy
        tier = user.tier if user else None
        # Scope by matched route *prefix* (e.g. "/proxy/"), never the full path.
        # Otherwise /proxy/httpbin/a and /proxy/httpbin/b get separate buckets and
        # a client can dodge the shared limit by varying the path.
        scope = "default"
        limit_kw: dict = {"scope": scope}
        try:
            from app.policies import get_policy_store
            policy = get_policy_store().resolve(tier=tier, route=path)
            algorithm = policy.algorithm
            limit_kw.update(
                limit=policy.limit,
                window_seconds=policy.window_seconds,
                capacity=policy.capacity,
                refill_rate=policy.refill_rate,
                fail_mode=policy.fail_mode,
            )
            scope = policy.name  # e.g. "default:/proxy/" or "pro:/api/public"
            limit_kw["scope"] = scope
        except Exception as e:
            logger.exception("Policy resolution failed for path=%s tier=%s: %s", path, tier, e)

        # --- Order matters: check IP first so a rejected IP never spends a user token ---
        results: list[RateLimitResult] = []

        ip_result = await self.limiter.check(
            f"ip:{client_ip}", algorithm=algorithm, **limit_kw
        )
        results.append(ip_result)
        if not ip_result.allowed:
            return self._reject(request, method, path, start, request_id, ip_result)

        if user and user.user_id:
            user_result = await self.limiter.check(
                f"user:{user.user_id}", algorithm=algorithm, **limit_kw
            )
            results.append(user_result)
            if not user_result.allowed:
                return self._reject(request, method, path, start, request_id, user_result)

        min_remaining = min(r.remaining for r in results) if results else 0
        request.state.rate_limited = False
        request.state.rate_limit_remaining = min_remaining

        response = await call_next(request)

        REQUEST_COUNT.labels(
            method=method, endpoint=_endpoint_label(path), status=str(response.status_code)
        ).inc()
        REQUEST_LATENCY.labels(method=method, endpoint=_endpoint_label(path)).observe(
            time.perf_counter() - start
        )

        if results:
            primary = results[0]
            response.headers["X-RateLimit-Limit"] = str(primary.limit)
            response.headers["X-RateLimit-Remaining"] = str(min_remaining)
            # Approximate reset: now + retry window when remaining is low
            response.headers["X-RateLimit-Reset"] = str(int(time.time()) + max(primary.retry_after, 1))
        response.headers["X-Request-Id"] = request_id
        return response

    def _reject(
        self,
        request: Request,
        method: str,
        path: str,
        start: float,
        request_id: str,
        rejected: RateLimitResult,
    ) -> JSONResponse:
        request.state.rate_limited = True
        request.state.rate_limit_remaining = rejected.remaining
        RATE_LIMITED.labels(algorithm=rejected.algorithm).inc()
        REQUEST_COUNT.labels(
            method=method, endpoint=_endpoint_label(path), status="429"
        ).inc()
        REQUEST_LATENCY.labels(method=method, endpoint=_endpoint_label(path)).observe(
            time.perf_counter() - start
        )
        retry = max(1, rejected.retry_after)
        return JSONResponse(
            status_code=429,
            content={
                "detail": "Rate limit exceeded",
                "algorithm": rejected.algorithm,
                "remaining": rejected.remaining,
                "limit": rejected.limit,
                "retry_after": retry,
                "fallback_used": rejected.fallback_used,
                "request_id": request_id,
            },
            headers={
                "X-RateLimit-Limit": str(rejected.limit),
                "X-RateLimit-Remaining": str(rejected.remaining),
                "X-RateLimit-Reset": str(int(time.time()) + retry),
                "Retry-After": str(retry),
                "X-Request-Id": request_id,
            },
        )
