"""
Outermost middleware – records every response, including 429s from the rate limiter.

DB write is fire-and-forget via asyncio.create_task so the response path is never blocked.
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Callable, Optional

from fastapi import Request, Response
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.types import ASGIApp

from app.database import get_db_session
from app.models import RequestLog

logger = logging.getLogger(__name__)


def _write_log_sync(
    method: str,
    path: str,
    status_code: int,
    user_id: Optional[str],
    client_ip: Optional[str],
    latency_ms: float,
    rate_limited: bool,
    remaining: Optional[int],
    user_agent: Optional[str],
    error: Optional[str],
) -> None:
    try:
        db = get_db_session()
        log = RequestLog(
            method=method,
            path=path,
            status_code=status_code,
            user_id=user_id,
            client_ip=client_ip,
            latency_ms=round(latency_ms, 2),
            rate_limited=rate_limited,
            remaining=remaining,
            user_agent=user_agent,
            error=error,
        )
        db.add(log)
        db.commit()
        db.close()
    except Exception as e:
        logger.warning("Failed to write request log: %s", e)


class RequestLoggingMiddleware(BaseHTTPMiddleware):
    def __init__(self, app: ASGIApp):
        super().__init__(app)

    async def dispatch(self, request: Request, call_next: Callable) -> Response:
        start = time.perf_counter()
        response: Optional[Response] = None
        error_msg: Optional[str] = None

        try:
            response = await call_next(request)
            return response
        except Exception as exc:
            error_msg = str(exc)
            raise
        finally:
            latency_ms = (time.perf_counter() - start) * 1000
            status_code = response.status_code if response is not None else 500

            rate_limited = getattr(request.state, "rate_limited", False)
            remaining = getattr(request.state, "rate_limit_remaining", None)
            user_id = getattr(request.state, "user_id", None)
            client_ip = getattr(request.state, "client_ip", None)
            user_agent = request.headers.get("user-agent")

            # Fire-and-forget – does not block the response
            asyncio.create_task(
                asyncio.to_thread(
                    _write_log_sync,
                    request.method,
                    str(request.url.path),
                    status_code,
                    user_id,
                    client_ip,
                    latency_ms,
                    rate_limited,
                    remaining,
                    user_agent,
                    error_msg,
                )
            )
