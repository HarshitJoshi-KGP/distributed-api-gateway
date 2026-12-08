"""
Reverse-proxy with round-robin across multiple upstreams and active health checks.
"""

from __future__ import annotations

import itertools
import logging
import time
from typing import Dict, List, Optional

import httpx
from fastapi import APIRouter, HTTPException, Request, Response

from app.config import get_settings

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/proxy", tags=["Proxy"])

_client: Optional[httpx.AsyncClient] = None

# name -> list of base URLs
_upstreams: Dict[str, List[str]] = {}
_rr_cycles: Dict[str, itertools.cycle] = {}
# url -> (healthy: bool, last_check: float)
_health: Dict[str, tuple] = {}
_HEALTH_INTERVAL = 10.0


async def get_http_client() -> httpx.AsyncClient:
    global _client
    if _client is None:
        # short connect timeout so a dead upstream fails fast instead of holding the request for 30 s
        _client = httpx.AsyncClient(
            timeout=httpx.Timeout(30.0, connect=3.0), follow_redirects=False
        )
    return _client


async def close_http_client() -> None:
    global _client
    if _client is not None:
        await _client.aclose()
        _client = None


def _parse_upstreams() -> Dict[str, List[str]]:
    """UPSTREAMS JSON: {"httpbin": "https://httpbin.org"} or
    {"search": ["http://s1:8000", "http://s2:8000"]}
    """
    import json
    settings = get_settings()
    try:
        raw = json.loads(settings.upstreams)
    except Exception:
        return {}
    result: Dict[str, List[str]] = {}
    for name, val in raw.items():
        if isinstance(val, list):
            result[name] = [str(u).rstrip("/") for u in val]
        else:
            result[name] = [str(val).rstrip("/")]
    return result


def refresh_upstreams() -> None:
    global _upstreams, _rr_cycles
    _upstreams = _parse_upstreams()
    _rr_cycles = {
        name: itertools.cycle(urls) for name, urls in _upstreams.items() if urls
    }


async def check_upstream_health(url: str) -> bool:
    client = await get_http_client()
    try:
        r = await client.get(f"{url}/health", timeout=2.0)
        return r.status_code < 500
    except Exception:
        try:
            r = await client.get(url, timeout=2.0)
            return r.status_code < 500
        except Exception:
            return False


async def pick_upstream(name: str) -> str:
    if not _upstreams:
        refresh_upstreams()
    urls = _upstreams.get(name)
    if not urls:
        raise HTTPException(status_code=404, detail=f"Unknown upstream: {name}")

    now = time.monotonic()
    # Prefer healthy instances
    healthy = []
    for u in urls:
        status = _health.get(u)
        if status is None or (now - status[1]) > _HEALTH_INTERVAL:
            ok = await check_upstream_health(u)
            _health[u] = (ok, now)
        else:
            ok = status[0]
        if ok:
            healthy.append(u)

    if not healthy:
        raise HTTPException(status_code=503, detail=f"No healthy instance for upstream: {name}")
    pool = healthy
    # Round-robin within the pool
    cycle = _rr_cycles.get(name)
    if cycle is None:
        _rr_cycles[name] = itertools.cycle(pool)
        cycle = _rr_cycles[name]
    # Advance until we land on a URL still in pool (simple approach)
    for _ in range(len(urls) + 1):
        candidate = next(cycle)
        if candidate in pool:
            return candidate
    return pool[0]


@router.get("/_upstreams", tags=["Proxy"])
async def list_upstreams():
    if not _upstreams:
        refresh_upstreams()
    now = time.monotonic()
    out = {}
    for name, urls in _upstreams.items():
        out[name] = []
        for u in urls:
            h = _health.get(u)
            out[name].append({
                "url": u,
                "healthy": h[0] if h else None,
                "checked_ago_s": round(now - h[1], 1) if h else None,
            })
    return out


@router.api_route(
    "/{upstream_name}/{path:path}",
    methods=["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"],
)
async def proxy(upstream_name: str, path: str, request: Request) -> Response:
    if ".." in path or path.startswith("/"):
        raise HTTPException(status_code=400, detail="Invalid path")

    base = await pick_upstream(upstream_name)
    url = f"{base}/{path}"
    if request.url.query:
        url = f"{url}?{request.url.query}"

    headers = {}
    for key in ("accept", "content-type", "user-agent", "accept-language"):
        if key in request.headers:
            headers[key] = request.headers[key]
    client_ip = getattr(request.state, "client_ip", None)
    if client_ip:
        headers["x-forwarded-for"] = client_ip
    req_id = getattr(request.state, "request_id", None)
    if req_id:
        headers["x-request-id"] = req_id

    body = await request.body()
    client = await get_http_client()

    try:
        upstream_resp = await client.request(
            method=request.method,
            url=url,
            headers=headers,
            content=body,
        )
    except httpx.RequestError as e:
        logger.error("Upstream request failed: %s", e)
        # Mark unhealthy
        _health[base] = (False, time.monotonic())
        raise HTTPException(status_code=502, detail=f"Upstream error: {e}") from e

    excluded = {"content-encoding", "content-length", "transfer-encoding", "connection"}
    resp_headers = {
        k: v for k, v in upstream_resp.headers.items() if k.lower() not in excluded
    }
    return Response(
        content=upstream_resp.content,
        status_code=upstream_resp.status_code,
        headers=resp_headers,
        media_type=upstream_resp.headers.get("content-type"),
    )
