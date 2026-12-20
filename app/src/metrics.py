"""Prometheus metrics — request counters and latency histogram.

Same metric names and labels as before, so existing alerts and dashboards keep
working. The `path` label is now the route *template* (computed after routing),
which keeps cardinality bounded even for /apps/<slug>/<anything>.
"""
import time

from prometheus_client import CONTENT_TYPE_LATEST, Counter, Histogram, generate_latest
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import Response

REQUEST_COUNT = Counter(
    "http_requests_total",
    "Total HTTP requests",
    ["method", "path", "status"],
)

REQUEST_LATENCY = Histogram(
    "http_request_duration_seconds",
    "HTTP request latency in seconds",
    ["method", "path"],
)


def _path_label(request: Request) -> str:
    route = request.scope.get("route")
    if route is not None:
        return route.path
    if request.url.path.startswith("/static"):
        return "/static"
    return "unmatched"


class PrometheusMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        start = time.perf_counter()
        status = 500
        try:
            response = await call_next(request)
            status = response.status_code
            return response
        finally:
            path = _path_label(request)
            REQUEST_LATENCY.labels(method=request.method, path=path).observe(
                time.perf_counter() - start
            )
            REQUEST_COUNT.labels(method=request.method, path=path, status=status).inc()


def metrics_response() -> Response:
    return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)
