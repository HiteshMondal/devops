"""Helpers for the deployment API: slugs, serialization, short-lived caches."""
import re
import time

from fastapi import HTTPException

from .deployer import get_backend
from .deployer.types import AppRef, AppStatus, DeployError, Health
from .models import DeployedApp

SLUG_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,38}[a-z0-9])?$")
_TTL = 3.0
_status_cache: dict = {"key": None, "at": 0.0, "value": {}}
_health_cache: dict = {"at": 0.0, "value": None}


def slugify(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:40].strip("-")


def check_slug(slug: str) -> str:
    if not SLUG_RE.fullmatch(slug):
        raise HTTPException(
            status_code=422,
            detail="Slug must be 1-40 characters: lowercase letters, digits and '-', "
                   "not starting or ending with '-'.",
        )
    return slug


def http_error(exc: DeployError) -> HTTPException:
    return HTTPException(status_code=exc.status_code, detail=str(exc))


def invalidate() -> None:
    _status_cache.update(key=None, at=0.0, value={})
    _health_cache.update(at=0.0, value=None)


def live_statuses(refs: list[AppRef]) -> dict[str, AppStatus]:
    """One backend call for the whole list, cached for a few seconds."""
    if not refs:
        return {}
    key = tuple(sorted((r.slug, r.kind, r.replicas) for r in refs))
    now = time.monotonic()
    if _status_cache["key"] == key and now - _status_cache["at"] < _TTL:
        return _status_cache["value"]
    value = get_backend().statuses(refs)
    _status_cache.update(key=key, at=now, value=value)
    return value


def backend_health() -> Health:
    now = time.monotonic()
    if _health_cache["value"] is None or now - _health_cache["at"] > 10:
        _health_cache.update(at=now, value=get_backend().check())
    return _health_cache["value"]


def app_out(app: DeployedApp, status: AppStatus, owner: str) -> dict:
    return {
        "slug": app.slug,
        "name": app.name,
        "description": app.description,
        "kind": app.kind,
        "status": status.state,
        "status_detail": status.detail,
        "revision": app.revision,
        "start_command": app.start_command,
        "size_bytes": app.size_bytes,
        "file_count": app.file_count,
        "owner_id": app.owner_id,
        "owner": owner,
        "open_url": f"/apps/{app.slug}/",
        "created_at": app.created_at.isoformat(),
        "updated_at": app.updated_at.isoformat(),
    }