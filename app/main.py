import logging
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, HTTPException, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
from pydantic import BaseModel
from starlette.responses import Response

from app.admin import router as admin_router
from app.auth import (
    Token,
    User,
    authenticate_user,
    create_access_token,
    get_current_user,
    require_user,
)
from app.config import get_settings
from app.database import init_db
from app.logging_middleware import RequestLoggingMiddleware
from app.metrics import RATE_LIMITED, REQUEST_COUNT, REQUEST_LATENCY  # noqa: F401
from app.policies import get_policy_store
from app.proxy import close_http_client, refresh_upstreams
from app.proxy import router as proxy_router
from app.rate_limit_middleware import RateLimitMiddleware
from app.rate_limiter import get_rate_limiter

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    logger.info("Starting API Gateway...")
    try:
        init_db()
        logger.info("Database tables ready")
    except Exception as e:
        logger.warning("Could not initialize DB at startup: %s", e)

    try:
        get_policy_store().load()
        logger.info("Policies loaded")
    except Exception as e:
        logger.warning("Policies not loaded: %s", e)

    refresh_upstreams()

    limiter = get_rate_limiter()
    await limiter.connect()
    if await limiter.health():
        logger.info("Redis connection OK")
    else:
        logger.warning("Redis is not reachable – fallback mode active")

    yield

    await limiter.close()
    await close_http_client()
    logger.info("Shutting down API Gateway")


settings = get_settings()

app = FastAPI(
    title="Distributed Rate Limiter + API Gateway",
    description=(
        "API gateway with Redis-backed atomic rate limiting (token bucket + sliding window), "
        "JWT auth, reverse-proxy to upstream services, request logging, and graceful degradation."
    ),
    version="1.2.0",
    lifespan=lifespan,
)

# Middleware order (Starlette): last added = outermost.
# Desired: CORS (outermost) → logging → rate-limit → routes
# so 429 responses still get CORS headers.
app.add_middleware(RateLimitMiddleware)
app.add_middleware(RequestLoggingMiddleware)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=[
        "X-RateLimit-Limit",
        "X-RateLimit-Remaining",
        "X-RateLimit-Reset",
        "Retry-After",
        "X-Request-Id",
    ],
)

app.include_router(proxy_router)
app.include_router(admin_router)


class LoginRequest(BaseModel):
    username: str
    password: str


@app.post("/auth/token", response_model=Token, tags=["Auth"])
def login(body: LoginRequest):
    """Obtain a JWT. Demo users: alice/alicepass, bob/bobpass, demo/demopass"""
    user = authenticate_user(body.username, body.password)
    if not user:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Incorrect username or password",
        )
    token = create_access_token(
        data={"sub": user.username, "user_id": user.user_id, "role": user.role, "tier": user.tier}
    )
    return Token(
        access_token=token,
        expires_in=settings.access_token_expire_minutes * 60,
    )


@app.get("/auth/me", tags=["Auth"])
def me(user: User = Depends(require_user)):
    return user


@app.get("/health", tags=["Ops"])
def health():
    return {"status": "ok"}


@app.get("/ready", tags=["Ops"])
async def ready():
    limiter = get_rate_limiter()
    redis_ok = await limiter.health()
    code = 200 if redis_ok else 503
    return JSONResponse(
        status_code=code,
        content={
            "status": "ready" if redis_ok else "degraded",
            "redis": redis_ok,
            "fallback_mode": settings.redis_fallback_mode,
        },
    )


@app.get("/metrics", tags=["Ops"])
def metrics():
    return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)


@app.get("/", tags=["Demo"])
def root():
    return {
        "service": settings.app_name,
        "message": "API Gateway is running. See /docs.",
        "features": [
            "JWT authentication",
            "Redis token-bucket & sliding-window rate limiting (Lua + Redis TIME)",
            "Per-user + per-IP limits (server-configured algorithm only)",
            "Reverse proxy to configured upstreams (/proxy/{name}/...)",
            "Graceful degradation when Redis is down",
            "Request logging to PostgreSQL (including 429s)",
            "Prometheus metrics",
        ],
    }


@app.get("/api/public", tags=["Demo"])
def public_endpoint():
    return {"message": "Public endpoint – subject to IP rate limit only"}


@app.get("/api/protected", tags=["Demo"])
def protected_endpoint(user: User = Depends(require_user)):
    return {
        "message": f"Hello {user.username}!",
        "user_id": user.user_id,
        "role": user.role,
    }


@app.get("/api/admin", tags=["Demo"])
def admin_endpoint(user: User = Depends(require_user)):
    if user.role != "admin":
        raise HTTPException(status_code=403, detail="Admin role required")
    return {"message": "Welcome, admin", "user": user.username}


@app.post("/api/echo", tags=["Demo"])
async def echo(payload: dict, user: User | None = Depends(get_current_user)):
    return {"received": payload, "user": user.username if user else None}
