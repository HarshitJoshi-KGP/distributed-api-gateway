from functools import lru_cache
from typing import Any, Dict, List

from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    app_name: str = "api-gateway"
    debug: bool = False
    secret_key: str = "change-me-in-production"
    access_token_expire_minutes: int = 60
    algorithm: str = "HS256"

    redis_url: str = "redis://localhost:6379/0"
    redis_socket_timeout: float = 0.3
    redis_connect_timeout: float = 0.3

    database_url: str = "postgresql://gateway:gateway@localhost:5432/gateway"

    default_algorithm: str = "token_bucket"  # or sliding_window
    default_rate_limit: int = 100
    default_rate_window_seconds: int = 60
    token_bucket_capacity: int = 100
    token_bucket_refill_rate: float = 10.0

    redis_fallback_mode: str = "fail_open"  # fail_open | fail_closed

    # Comma-separated IPs or CIDRs that are allowed to set X-Forwarded-For
    # Examples: 10.0.0.1, 192.168.0.0/16, 127.0.0.1
    trusted_proxies: str = ""

    # JSON map of path prefix -> upstream base URL
    upstreams: str = '{"httpbin":"https://httpbin.org"}'

    @field_validator("trusted_proxies", mode="before")
    @classmethod
    def parse_trusted(cls, v: Any) -> str:
        if v is None:
            return ""
        return str(v)

    def trusted_proxy_list(self) -> List[str]:
        if not self.trusted_proxies.strip():
            return []
        return [p.strip() for p in self.trusted_proxies.split(",") if p.strip()]

    def upstream_map(self) -> Dict[str, str]:
        import json
        try:
            return json.loads(self.upstreams)
        except Exception:
            return {}


@lru_cache
def get_settings() -> Settings:
    return Settings()
