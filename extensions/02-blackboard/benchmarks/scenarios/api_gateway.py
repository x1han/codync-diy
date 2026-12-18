"""Scenario 3: API gateway style multi-repo workload."""

from . import api_pipeline, api_ratelimit, api_routing

SCENARIO = {
    "id": "api-gateway",
    "title": "API gateway routing, rate limiting, and response pipeline",
    "description": (
        "Route pattern matching and query helpers, fixed/sliding/tiered rate limiters with "
        "retry timing, and gateway pipeline helpers (headers, Cache-Control, JSON merge patch, "
        "pagination, ETags, middleware chain)."
    ),
    "repos": {
        "routing": api_routing.REPO,
        "ratelimit": api_ratelimit.REPO,
        "pipeline": api_pipeline.REPO,
    },
}
