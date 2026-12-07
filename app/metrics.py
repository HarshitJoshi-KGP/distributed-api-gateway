"""Prometheus metrics – imported by middleware and main without circular imports."""

from prometheus_client import Counter, Histogram

REQUEST_COUNT = Counter(
    "gateway_requests_total",
    "Total requests handled by the gateway",
    ["method", "endpoint", "status"],
)

REQUEST_LATENCY = Histogram(
    "gateway_request_latency_seconds",
    "Request latency in seconds",
    ["method", "endpoint"],
    buckets=(0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5),
)

RATE_LIMITED = Counter(
    "gateway_rate_limited_total",
    "Requests rejected by the rate limiter",
    ["algorithm"],
)
