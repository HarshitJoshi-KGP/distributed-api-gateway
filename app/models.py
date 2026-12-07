from datetime import datetime

from sqlalchemy import Boolean, Column, DateTime, Float, Index, Integer, String, Text
from sqlalchemy.orm import declarative_base

Base = declarative_base()


class RequestLog(Base):
    __tablename__ = "request_logs"

    id = Column(Integer, primary_key=True, autoincrement=True)
    timestamp = Column(DateTime, default=datetime.utcnow, index=True)
    method = Column(String(10), nullable=False)
    path = Column(String(512), nullable=False)
    status_code = Column(Integer, nullable=False)
    user_id = Column(String(128), nullable=True, index=True)
    client_ip = Column(String(64), nullable=True, index=True)
    latency_ms = Column(Float, nullable=True)
    rate_limited = Column(Boolean, default=False)
    remaining = Column(Integer, nullable=True)
    user_agent = Column(Text, nullable=True)
    error = Column(Text, nullable=True)

    __table_args__ = (
        Index("ix_request_logs_timestamp_user", "timestamp", "user_id"),
    )


class RateLimitOverride(Base):
    """Optional per-user or per-IP custom limits (table present for future use)."""
    __tablename__ = "rate_limit_overrides"

    id = Column(Integer, primary_key=True, autoincrement=True)
    key = Column(String(256), unique=True, nullable=False)
    limit = Column(Integer, nullable=False)
    window_seconds = Column(Integer, nullable=False, default=60)
    capacity = Column(Integer, nullable=True)
    refill_rate = Column(Float, nullable=True)
    enabled = Column(Boolean, default=True)
    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)
