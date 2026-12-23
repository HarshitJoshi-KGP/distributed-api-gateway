import hashlib
from datetime import datetime, timedelta, timezone
from typing import Optional

from fastapi import Depends, HTTPException, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from jose import JWTError, jwt
from passlib.context import CryptContext
from pydantic import BaseModel

from app.config import get_settings

pwd_context = CryptContext(schemes=["bcrypt"], deprecated="auto")
security = HTTPBearer(auto_error=False)

DEMO_USERS = {
    "alice": {
        "username": "alice",
        "hashed_password": pwd_context.hash("alicepass"),
        "user_id": "user-alice",
        "role": "user",
        "tier": "free",
    },
    "bob": {
        "username": "bob",
        "hashed_password": pwd_context.hash("bobpass"),
        "user_id": "user-bob",
        "role": "admin",
        "tier": "admin",
    },
    "demo": {
        "username": "demo",
        "hashed_password": pwd_context.hash("demopass"),
        "user_id": "user-demo",
        "role": "user",
        "tier": "pro",
    },
}


class Token(BaseModel):
    access_token: str
    token_type: str = "bearer"
    expires_in: int


class User(BaseModel):
    username: str
    user_id: str
    role: str = "user"
    tier: str = "free"
    auth_method: str = "jwt"  # jwt | api_key


def verify_password(plain: str, hashed: str) -> bool:
    return pwd_context.verify(plain, hashed)


def authenticate_user(username: str, password: str) -> Optional[User]:
    user = DEMO_USERS.get(username)
    if not user or not verify_password(password, user["hashed_password"]):
        return None
    return User(
        username=user["username"],
        user_id=user["user_id"],
        role=user["role"],
        tier=user.get("tier", "free"),
        auth_method="jwt",
    )


def create_access_token(data: dict, expires_delta: Optional[timedelta] = None) -> str:
    settings = get_settings()
    to_encode = data.copy()
    expire = datetime.now(timezone.utc) + (
        expires_delta or timedelta(minutes=settings.access_token_expire_minutes)
    )
    to_encode.update({"exp": expire})
    return jwt.encode(to_encode, settings.secret_key, algorithm=settings.algorithm)


def user_from_api_key(api_key: str) -> Optional[User]:
    """Resolve an API key via the policy store."""
    from app.policies import get_policy_store

    store = get_policy_store()
    if api_key in store.list_blocked():
        return None
    info = store.api_key_info(api_key)
    if not info:
        return None
    # The id goes into Redis keys and the request log, so it must not contain the key itself.
    tier = info.get("tier", "free")
    name = info.get("name", api_key)
    role = "admin" if tier == "admin" else "user"
    return User(
        username=name,
        user_id="apikey:" + hashlib.sha256(api_key.encode()).hexdigest()[:12],
        role=role,
        tier=tier,
        auth_method="api_key",
    )


def get_current_user(
    request: Request,
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(security),
) -> Optional[User]:
    # Reuse user decoded by rate-limit middleware if present
    existing = getattr(request.state, "user", None)
    if existing is not None:
        return existing

    # API key header
    api_key = request.headers.get("x-api-key")
    if api_key:
        user = user_from_api_key(api_key)
        if user:
            request.state.user = user
            return user

    if credentials is None:
        return None
    settings = get_settings()
    try:
        payload = jwt.decode(
            credentials.credentials,
            settings.secret_key,
            algorithms=[settings.algorithm],
        )
        username: str = payload.get("sub")
        user_id: str = payload.get("user_id")
        role: str = payload.get("role", "user")
        tier: str = payload.get("tier", "free")
        if not username or not user_id:
            return None
        user = User(username=username, user_id=user_id, role=role, tier=tier, auth_method="jwt")
        request.state.user = user
        return user
    except JWTError:
        return None


def require_user(user: Optional[User] = Depends(get_current_user)) -> User:
    if user is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentication required",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return user
