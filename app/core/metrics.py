"""Prometheus metrics.

With several uvicorn workers, set PROMETHEUS_MULTIPROC_DIR (the Docker image
does) so /metrics aggregates all worker processes instead of showing one.
"""
import os

from prometheus_client import (
    CONTENT_TYPE_LATEST,
    CollectorRegistry,
    Counter,
    Histogram,
    generate_latest,
)
from prometheus_client import multiprocess

HTTP_REQUESTS = Counter(
    "http_requests_total", "HTTP requests", ["method", "route", "status"]
)
HTTP_LATENCY = Histogram(
    "http_request_duration_seconds",
    "HTTP request latency",
    ["method", "route"],
    buckets=(0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5),
)
CACHE_LOOKUPS = Counter(
    "url_cache_lookups_total", "Redirect cache lookups", ["result"]
)  # result: hit | miss | negative_hit | bypass
REDIRECTS = Counter("url_redirects_total", "Redirect outcomes", ["outcome"])
CLICKS_FLUSHED = Counter("url_clicks_flushed_total", "Clicks written to the database")
REDIS_ERRORS = Counter("redis_errors_total", "Redis command failures", ["operation"])
RATE_LIMITED = Counter("rate_limited_total", "Requests rejected by rate limiting")


def render_metrics() -> tuple[bytes, str]:
    if os.environ.get("PROMETHEUS_MULTIPROC_DIR"):
        registry = CollectorRegistry()
        multiprocess.MultiProcessCollector(registry)
        return generate_latest(registry), CONTENT_TYPE_LATEST
    return generate_latest(), CONTENT_TYPE_LATEST
