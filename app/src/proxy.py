"""Reverse proxy: /apps/<slug>/<path>  ->  the deployed app's in-cluster Service.

Safe by construction: the upstream host is derived from a validated slug
(app-<slug>.<namespace>.svc), never from user input. The platform's Authorization
header and cookies are never forwarded, and the app's Set-Cookie is dropped.
"""
import re
import time
from contextlib import contextmanager
from dataclasses import dataclass
from urllib.parse import quote, urlsplit

import httpx
from fastapi import Request, Response
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse
from starlette.background import BackgroundTask

from .auth import client_ip
from .config import config
from .deployer import bundle as bundle_lib
from .deployer import get_backend
from .deployments import SLUG_RE
from .deps import db_session
from .middleware import get_request_id
from .models import DeployedApp

_HOP = {"connection", "keep-alive", "proxy-authenticate", "proxy-authorization",
        "te", "trailers", "transfer-encoding", "upgrade"}
_DROP_REQUEST = _HOP | {"host", "authorization", "cookie", "accept-encoding", "forwarded",
                        "x-forwarded-for", "x-forwarded-host", "x-forwarded-proto",
                        "x-forwarded-prefix", "x-real-ip", "x-request-id"}
_DROP_RESPONSE = _HOP | {"set-cookie", "content-security-policy", "content-security-policy-report-only",
                         "x-frame-options", "access-control-allow-origin",
                         "access-control-allow-credentials", "access-control-allow-methods",
                         "access-control-allow-headers", "access-control-expose-headers",
                         "access-control-max-age"}
_MAX_REWRITE = 2 * 1024 * 1024
_ATTR = re.compile(r"""(\b(?:href|src|action|poster)\s*=\s*)(["'])/(?!/)""", re.IGNORECASE)
_CSS_URL = re.compile(r"""(url\(\s*)(["']?)/(?!/)""", re.IGNORECASE)


@dataclass(frozen=True)
class AppInfo:
    slug: str
    kind: str
    replicas: int


_info_cache: dict[str, tuple[float, AppInfo | None]] = {}
_INFO_TTL = 5.0
_client: httpx.AsyncClient | None = None


def forget(slug: str | None = None) -> None:
    if slug is None:
        _info_cache.clear()
    else:
        _info_cache.pop(slug, None)


def _get_client() -> httpx.AsyncClient:
    global _client
    if _client is None:
        _client = httpx.AsyncClient(
            timeout=httpx.Timeout(30.0, connect=5.0),
            follow_redirects=False,
            limits=httpx.Limits(max_connections=100, max_keepalive_connections=20),
        )
    return _client


async def close_client() -> None:
    global _client
    if _client is not None:
        await _client.aclose()
        _client = None


def rewrite_root_paths(text: str, prefix: str) -> str:
    """href="/x" -> href="/apps/<slug>/x" (and url(/x) in CSS). Relative URLs are untouched."""
    text = _ATTR.sub(lambda mo: f"{mo.group(1)}{mo.group(2)}{prefix}/", text)
    return _CSS_URL.sub(lambda mo: f"{mo.group(1)}{mo.group(2)}{prefix}/", text)


def _rewrite_location(location: str, slug: str, prefix: str) -> str:
    parts = urlsplit(location)
    if parts.scheme or parts.netloc:
        if parts.hostname and parts.hostname.startswith(f"app-{slug}."):
            return prefix + (parts.path or "/") + (f"?{parts.query}" if parts.query else "")
        return location
    if location.startswith("/") and not location.startswith("//"):
        return prefix + location
    return location


def _csp() -> str:
    if config.DEPLOYER_SANDBOX:
        return "sandbox allow-scripts allow-forms allow-popups allow-modals allow-downloads"
    return "frame-ancestors 'none'"


def _cors(request: Request) -> dict[str, str]:
    if not config.DEPLOYER_SANDBOX:      # sandboxed docs have an opaque origin and need CORS
        return {}
    headers = {"Access-Control-Allow-Origin": "*"}
    if request.method == "OPTIONS":
        headers["Access-Control-Allow-Methods"] = "GET, HEAD, POST, PUT, PATCH, DELETE, OPTIONS"
        headers["Access-Control-Allow-Headers"] = request.headers.get("access-control-request-headers", "*")
        headers["Access-Control-Max-Age"] = "600"
    return headers


def _error(request: Request, status: int, title: str, message: str) -> Response:
    if "text/html" in request.headers.get("accept", ""):
        html = (
            "<!doctype html><meta charset=utf-8><title>" + title + "</title>"
            "<body style='font:16px system-ui;max-width:32rem;margin:4rem auto;padding:0 1rem'>"
            "<h1>" + title + "</h1><p>" + message + "</p><p><a href='/'>&larr; Back to Deploy Hub</a></p>"
        )
        return HTMLResponse(html, status_code=status)
    return JSONResponse({"detail": message}, status_code=status)


def _lookup(provider, slug: str) -> AppInfo | None:
    hit = _info_cache.get(slug)
    now = time.monotonic()
    if hit and now - hit[0] < _INFO_TTL:
        return hit[1]
    with contextmanager(provider)() as session:     # honours dependency overrides (tests)
        row = (
            session.query(DeployedApp.kind, DeployedApp.replicas)
            .filter(DeployedApp.slug == slug)
            .first()
        )
    info = AppInfo(slug, row[0], row[1]) if row else None
    if len(_info_cache) > 256:
        _info_cache.clear()
    _info_cache[slug] = (now, info)
    return info


def _serve_from_bundle(provider, request: Request, info: AppInfo, path: str, cors: dict) -> Response:
    if info.kind != "static":
        return _error(request, 503, "Not available", "This app needs a Kubernetes cluster to run.")
    if request.method not in ("GET", "HEAD"):
        return _error(request, 405, "Method not allowed", "Static sites only answer GET and HEAD.")
    with contextmanager(provider)() as session:
        row = (
            session.query(DeployedApp.bundle, DeployedApp.bundle_sha256)
            .filter(DeployedApp.slug == info.slug)
            .first()
        )
    found = bundle_lib.lookup_static(row[0], row[1], path) if row else None
    if found is None:
        return _error(request, 404, "Not found", "That file does not exist in this site.")
    body, ctype = found
    headers = {**cors, "Content-Security-Policy": _csp(), "Cache-Control": "no-cache"}
    return Response(body, media_type=ctype, headers=headers)


async def proxy_request(request: Request, slug: str, path: str) -> Response:
    if not SLUG_RE.fullmatch(slug):
        return _error(request, 404, "App not found", "There is no app at this address.")
    provider = request.app.dependency_overrides.get(db_session, db_session)
    info = await run_in_threadpool(_lookup, provider, slug)
    if info is None:
        return _error(request, 404, "App not found", "There is no app at this address.")
    if info.replicas == 0:
        return _error(request, 503, "App stopped", "This app is stopped. Its owner can start it from Deploy Hub.")

    cors = _cors(request)
    if request.method == "OPTIONS" and "access-control-request-method" in request.headers:
        return Response(status_code=204, headers=cors)       # CORS preflight: answered here

    base = get_backend().target_url(slug)
    if base is None:
        return await run_in_threadpool(_serve_from_bundle, provider, request, info, path, cors)
    return await _forward(request, slug, base, path, cors)

def _declared_length(headers) -> int | None:
    try:
        return int(headers["content-length"])
    except (KeyError, ValueError):
        return None


async def _read_capped(upstream, limit: int):
    """(body, None) if it fits in `limit`, else (None, stream) replaying what was read, then the rest."""
    chunks, size, stream = [], 0, upstream.aiter_raw()
    async for chunk in stream:
        chunks.append(chunk)
        size += len(chunk)
        if size > limit:
            async def replay():
                for c in chunks:
                    yield c
                async for c in stream:
                    yield c
            return None, replay()
    return b"".join(chunks), None

async def _forward(request: Request, slug: str, base: str, path: str, cors: dict) -> Response:
    prefix = f"/apps/{slug}"
    headers = {k: v for k, v in request.headers.items() if k.lower() not in _DROP_REQUEST}
    headers.update({
        "accept-encoding": "identity",
        "x-forwarded-prefix": prefix,
        "x-forwarded-for": client_ip(request),
        "x-forwarded-host": request.headers.get("x-forwarded-host") or request.headers.get("host", ""),
        "x-forwarded-proto": request.headers.get("x-forwarded-proto") or request.url.scheme,
        "x-request-id": get_request_id(),
    })
    has_body = request.method not in ("GET", "HEAD", "OPTIONS")
    client = _get_client()
    try:
        upstream_request = client.build_request(
            request.method,
            f"{base}/{quote(path, safe='/:@!$&()*+,;=-._~')}",
            params=request.query_params.multi_items(),
            headers=headers,
            content=request.stream() if has_body else None,
        )
        upstream = await client.send(upstream_request, stream=True)
    except httpx.TimeoutException:
        return _error(request, 504, "App timed out", "The app took too long to answer.")
    except httpx.HTTPError:
        return _error(request, 502, "App unavailable",
                      "The app is starting, stopped or crashed. Check its status and Logs in Deploy Hub.")

    out = {k: v for k, v in upstream.headers.items() if k.lower() not in _DROP_RESPONSE}
    if "location" in out:
        out["location"] = _rewrite_location(out["location"], slug, prefix)
    out["content-security-policy"] = _csp()
    out.update(cors)

    ctype = upstream.headers.get("content-type", "").split(";")[0].strip().lower()
    declared = _declared_length(upstream.headers)
    if (
        ctype in ("text/html", "text/css")
        and "content-encoding" not in upstream.headers
        and request.method != "HEAD"
        and upstream.status_code not in (204, 304)
        and (declared is None or declared <= _MAX_REWRITE)
    ):
        raw, rest = await _read_capped(upstream, _MAX_REWRITE)
        if raw is None:   # over the cap: pass through untouched
            return StreamingResponse(rest, status_code=upstream.status_code, headers=out,
                                     background=BackgroundTask(upstream.aclose))
        await upstream.aclose()
        encoding = upstream.encoding or "utf-8"
        body = rewrite_root_paths(raw.decode(encoding, errors="replace"), prefix).encode(encoding, errors="replace")
        out.pop("content-length", None)
        return Response(body, status_code=upstream.status_code, headers=out)

    return StreamingResponse(
        upstream.aiter_raw(),
        status_code=upstream.status_code,
        headers=out,
        background=BackgroundTask(upstream.aclose),
    )