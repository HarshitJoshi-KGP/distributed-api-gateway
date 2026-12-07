"""YAML policy loader with validation and hot-reload."""

from __future__ import annotations

import logging
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Optional

import yaml

from app.rate_limiter import RateLimitAlgorithm

logger = logging.getLogger(__name__)

DEFAULT_PATH = Path(__file__).resolve().parent.parent / "config" / "policies.yaml"


@dataclass
class ResolvedPolicy:
    name: str
    algorithm: RateLimitAlgorithm
    limit: int
    window_seconds: int = 60
    refill_rate: float = 1.0
    capacity: int = 100
    cost: int = 1
    fail_mode: str = "fail_open"
    # Matched route *prefix* from policies.yaml (e.g. "/proxy/"), or "*" for defaults.
    # Used as Redis bucket scope so all paths under one policy share one limit.
    matched_route: str = "*"


@dataclass
class PolicyStore:
    raw: Dict[str, Any] = field(default_factory=dict)
    path: Path = DEFAULT_PATH
    mtime: float = 0.0
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def load(self, path: Optional[Path] = None) -> None:
        path = path or self.path
        with open(path) as f:
            data = yaml.safe_load(f) or {}
        self._validate(data)
        with self._lock:
            self.raw = data
            self.path = path
            self.mtime = path.stat().st_mtime
        logger.info("Policies loaded from %s", path)

    def maybe_reload(self) -> bool:
        """Hot-reload if the file changed. Returns True if reloaded."""
        try:
            mtime = self.path.stat().st_mtime
        except FileNotFoundError:
            return False
        if mtime <= self.mtime:
            return False
        try:
            self.load(self.path)
            return True
        except Exception as e:
            logger.error("Hot-reload failed, keeping old config: %s", e)
            return False

    def _validate(self, data: Dict[str, Any]) -> None:
        if not isinstance(data, dict):
            raise ValueError("policies root must be a mapping")
        for section in ("defaults", "tiers", "routes"):
            if section in data and not isinstance(data[section], dict):
                raise ValueError(f"{section} must be a mapping")
        # Validate algorithm names
        algos = {a.value for a in RateLimitAlgorithm}
        for section_name in ("defaults",):
            sec = data.get(section_name) or {}
            algo = sec.get("algorithm")
            if algo and algo not in algos:
                raise ValueError(f"unknown algorithm in defaults: {algo}")
        for name, sec in (data.get("tiers") or {}).items():
            algo = (sec or {}).get("algorithm")
            if algo and algo not in algos:
                raise ValueError(f"unknown algorithm in tier {name}: {algo}")
        for name, sec in (data.get("routes") or {}).items():
            algo = (sec or {}).get("algorithm")
            if algo and algo not in algos:
                raise ValueError(f"unknown algorithm in route {name}: {algo}")

    def resolve(
        self,
        tier: Optional[str] = None,
        route: Optional[str] = None,
    ) -> ResolvedPolicy:
        self.maybe_reload()
        base: Dict[str, Any] = dict(self.raw.get("defaults") or {})
        if tier and tier in (self.raw.get("tiers") or {}):
            base.update(self.raw["tiers"][tier] or {})
        # Longest matching route prefix wins
        routes = self.raw.get("routes") or {}
        if route:
            best = ""
            for prefix in routes:
                if route.startswith(prefix) and len(prefix) > len(best):
                    best = prefix
            if best:
                base.update(routes[best] or {})

        algo_name = base.get("algorithm", "token_bucket")
        try:
            algo = RateLimitAlgorithm(algo_name)
        except ValueError:
            algo = RateLimitAlgorithm.TOKEN_BUCKET

        matched = best if route else "*"
        if not matched:
            matched = "*"
        # name is tier + matched prefix (NOT the full request path)
        return ResolvedPolicy(
            name=f"{tier or 'default'}:{matched}",
            algorithm=algo,
            limit=int(base.get("limit", 100)),
            window_seconds=int(base.get("window_seconds", 60)),
            refill_rate=float(base.get("refill_rate", 1.0)),
            capacity=int(base.get("capacity", base.get("limit", 100))),
            cost=int(base.get("cost", 1)),
            fail_mode=str(base.get("fail_mode", "fail_open")),
            matched_route=matched,
        )

    def api_key_info(self, key: str) -> Optional[Dict[str, Any]]:
        self.maybe_reload()
        return (self.raw.get("api_keys") or {}).get(key)

    def list_blocked(self) -> list:
        return list(self.raw.get("blocked_keys") or [])

    def block_key(self, key: str) -> None:
        with self._lock:
            blocked = list(self.raw.get("blocked_keys") or [])
            if key not in blocked:
                blocked.append(key)
            self.raw["blocked_keys"] = blocked

    def unblock_key(self, key: str) -> None:
        with self._lock:
            blocked = list(self.raw.get("blocked_keys") or [])
            self.raw["blocked_keys"] = [k for k in blocked if k != key]


_store: Optional[PolicyStore] = None


def get_policy_store() -> PolicyStore:
    global _store
    if _store is None:
        _store = PolicyStore()
        if DEFAULT_PATH.exists():
            try:
                _store.load()
            except Exception as e:
                logger.warning("Could not load policies.yaml: %s", e)
        else:
            _store.raw = {
                "defaults": {
                    "algorithm": "token_bucket",
                    "limit": 100,
                    "capacity": 100,
                    "refill_rate": 10,
                }
            }
    return _store
