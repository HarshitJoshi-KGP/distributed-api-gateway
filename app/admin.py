"""Small admin API: view usage, block/unblock keys, reload config."""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from app.auth import User, require_user
from app.policies import get_policy_store
from app.rate_limiter import get_rate_limiter

router = APIRouter(prefix="/admin", tags=["Admin"])


def require_admin(user: User = Depends(require_user)) -> User:
    if user.role != "admin":
        raise HTTPException(status_code=403, detail="Admin role required")
    return user


class BlockRequest(BaseModel):
    key: str


@router.get("/policies")
async def view_policies(_admin: User = Depends(require_admin)):
    store = get_policy_store()
    store.maybe_reload()
    return {
        "defaults": store.raw.get("defaults"),
        "tiers": store.raw.get("tiers"),
        "routes": list((store.raw.get("routes") or {}).keys()),
        "blocked_keys": store.list_blocked(),
    }


@router.post("/reload")
async def reload_config(_admin: User = Depends(require_admin)):
    store = get_policy_store()
    try:
        store.load()
        return {"status": "reloaded", "path": str(store.path)}
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Invalid config: {e}") from e


@router.post("/block")
async def block_key(body: BlockRequest, _admin: User = Depends(require_admin)):
    store = get_policy_store()
    store.block_key(body.key)
    return {"status": "blocked", "key": body.key}


@router.post("/unblock")
async def unblock_key(body: BlockRequest, _admin: User = Depends(require_admin)):
    store = get_policy_store()
    store.unblock_key(body.key)
    return {"status": "unblocked", "key": body.key}


@router.get("/usage/{identifier}")
async def usage(identifier: str, _admin: User = Depends(require_admin)):
    """Best-effort peek at Redis keys for an identifier."""
    limiter = get_rate_limiter()
    if not limiter._redis:
        return {"identifier": identifier, "keys": {}, "note": "Redis unavailable"}
    keys = {}
    for prefix in ("tb", "sw", "fw", "swc", "lb"):
        pattern = f"{prefix}:{identifier}*"
        found = []
        async for k in limiter._redis.scan_iter(pattern):
            val = await limiter._redis.hgetall(k)
            if not val:
                val = await limiter._redis.get(k)
            found.append({"key": k, "value": val})
        if found:
            keys[prefix] = found
    return {"identifier": identifier, "keys": keys}
