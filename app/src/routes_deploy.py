"""Deployment catalog + management API, and the /apps/<slug>/ entry points."""
import logging
from typing import Annotated

from fastapi import APIRouter, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import RedirectResponse
from sqlalchemy import func
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, undefer

from . import nosql, proxy
from .config import config
from .deployer import get_backend
from .deployer.bundle import KINDS, Bundle, BundleError, process_upload
from .deployer.types import AppRef, AppSpec, AppStatus, DeployError
from .deployments import (
    SLUG_RE,
    app_out,
    backend_health,
    check_slug,
    http_error,
    invalidate,
    live_statuses,
    slugify,
)
from .deps import CurrentUser, DBSession, OptionalUser, PageParam, PageSizeParam
from .models import DeployedApp, User, utcnow_naive
from .permissions import can_deploy, can_manage

logger = logging.getLogger("uvicorn.error")
router = APIRouter(prefix="/api/v1", tags=["deployments"])
apps_router = APIRouter(tags=["apps"])


# ── helpers ──────────────────────────────────────────────────────────────────

def _ref(app: DeployedApp) -> AppRef:
    return AppRef(app.slug, app.kind, app.replicas)


def _spec(app: DeployedApp) -> AppSpec:
    return AppSpec(
        slug=app.slug, name=app.name, kind=app.kind, start_command=app.start_command,
        revision=app.revision, sha256=app.bundle_sha256, bundle=app.bundle,
    )


def _load(session: Session, slug: str, *, with_bundle: bool = False) -> DeployedApp:
    if not SLUG_RE.fullmatch(slug):
        raise HTTPException(status_code=404, detail="App not found")
    query = session.query(DeployedApp).filter(DeployedApp.slug == slug)
    if with_bundle:
        query = query.options(undefer(DeployedApp.bundle))
    app = query.first()
    if app is None:
        raise HTTPException(status_code=404, detail="App not found")
    return app


def _require_manage(session: Session, user: User, app: DeployedApp) -> None:
    if not can_manage(session, user, app):
        raise HTTPException(status_code=403, detail="Only the app's owner or an admin can do that")


def _serialize(session: Session, app: DeployedApp) -> dict:
    owner = session.get(User, app.owner_id)
    status = live_statuses([_ref(app)]).get(app.slug, AppStatus("unknown"))
    return app_out(app, status, owner.email.split("@")[0] if owner else "unknown")


def _changed(slug: str) -> None:
    invalidate()
    proxy.forget(slug)


def _read_upload(file: UploadFile) -> bytes:
    limit = config.DEPLOYER_MAX_UPLOAD_BYTES
    raw = file.file.read(limit + 1)
    if len(raw) > limit:
        raise HTTPException(status_code=413, detail=f"Upload too large (limit {limit // 1024} KiB).")
    if not raw:
        raise HTTPException(status_code=422, detail="The uploaded file is empty.")
    return raw


def _process(file: UploadFile, raw: bytes, kind: str, start_command: str) -> Bundle:
    try:
        return process_upload(file.filename or "", raw, kind, start_command)
    except BundleError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


def _apply_bundle(app: DeployedApp, bundle: Bundle) -> None:
    app.kind = bundle.kind
    app.start_command = bundle.start_command
    app.bundle = bundle.data
    app.bundle_sha256 = bundle.sha256
    app.size_bytes = bundle.unpacked_size
    app.file_count = bundle.file_count


def _best_effort_delete(slug: str) -> None:
    try:
        get_backend().delete(slug)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Cleanup of %s failed: %s", slug, exc)


# ── platform info + catalog (public) ─────────────────────────────────────────

@router.get("/platform")
def platform_info(session: DBSession, user: OptionalUser):
    backend = get_backend()
    health = backend_health()
    allowed = bool(user and can_deploy(session, user))
    return {
        "backend": backend.name,
        "ready": health.ready,
        "detail": health.detail if allowed and not health.ready else (
            "" if health.ready else "Deployments are temporarily unavailable."),
        "kinds": [k for k in KINDS if backend.supports(k)],
        "limits": {
            "max_upload_kib": config.DEPLOYER_MAX_UPLOAD_BYTES // 1024,
            "max_apps": config.DEPLOYER_MAX_APPS,
        },
    }


@router.get("/deployments")
def list_deployments(session: DBSession, page: PageParam = 1, page_size: PageSizeParam = 20):
    total = session.query(func.count(DeployedApp.id)).scalar() or 0
    rows = (
        session.query(DeployedApp, User.email)
        .join(User, User.id == DeployedApp.owner_id)
        .order_by(DeployedApp.created_at.desc(), DeployedApp.id.desc())
        .offset((page - 1) * page_size)
        .limit(page_size)
        .all()
    )
    statuses = live_statuses([_ref(app) for app, _ in rows])
    return {
        "items": [
            app_out(app, statuses.get(app.slug, AppStatus("unknown")), email.split("@")[0])
            for app, email in rows
        ],
        "page": page,
        "page_size": page_size,
        "total": total,
        "total_pages": (total + page_size - 1) // page_size,
    }


@router.get("/deployments/{slug}")
def get_deployment(slug: str, session: DBSession):
    return _serialize(session, _load(session, slug))


# ── create / update / control ────────────────────────────────────────────────

@router.post("/deployments", status_code=201)
def create_deployment(
    current_user: CurrentUser,
    session: DBSession,
    name: Annotated[str, Form(min_length=1, max_length=100)],
    file: Annotated[UploadFile, File()],
    description: Annotated[str, Form(max_length=1000)] = "",
    slug: Annotated[str, Form(max_length=40)] = "",
    kind: Annotated[str, Form()] = "auto",
    start_command: Annotated[str, Form(max_length=300)] = "",
):
    if not can_deploy(session, current_user):
        raise HTTPException(status_code=403, detail="Your account is not allowed to deploy apps.")

    name = name.strip()
    if not name:
        raise HTTPException(status_code=422, detail="Name is required.")
    slug = check_slug(slug.strip().lower() or slugify(name))
    kind = kind.strip().lower() or "auto"
    if kind != "auto" and kind not in KINDS:
        raise HTTPException(status_code=422, detail=f"Type must be auto, {', '.join(KINDS)}.")
    conflict = HTTPException(status_code=409, detail=f"An app with the address '{slug}' already exists.")
    if session.query(DeployedApp.id).filter(DeployedApp.slug == slug).first():
        raise conflict
    if (session.query(func.count(DeployedApp.id)).scalar() or 0) >= config.DEPLOYER_MAX_APPS:
        raise HTTPException(
            status_code=409,
            detail=f"Platform limit reached ({config.DEPLOYER_MAX_APPS} apps). Delete one first.",
        )

    bundle = _process(file, _read_upload(file), kind, start_command)
    backend = get_backend()
    if not backend.supports(bundle.kind):
        raise HTTPException(
            status_code=422,
            detail=f"The '{backend.name}' backend cannot run {bundle.kind} apps "
                   "(no Kubernetes cluster available).",
        )

    app = DeployedApp(
        slug=slug, name=name, description=description.strip(),
        owner_id=current_user.id, revision=1, replicas=1,
    )
    _apply_bundle(app, bundle)
    session.add(app)
    try:
        session.flush()
    except IntegrityError:
        session.rollback()
        raise conflict
    try:
        backend.deploy(_spec(app), 1)
    except DeployError as exc:
        _best_effort_delete(slug)
        raise http_error(exc) from exc

    kind_final = app.kind
    session.commit()
    _changed(slug)
    nosql.log_activity(current_user.id, "app_deployed", slug=slug, kind=kind_final)
    return _serialize(session, app)


@router.post("/deployments/{slug}/redeploy")
def redeploy(
    slug: str,
    current_user: CurrentUser,
    session: DBSession,
    file: Annotated[UploadFile | None, File()] = None,
    start_command: Annotated[str, Form(max_length=300)] = "",
):
    """With a file: ship new code. Without: restart with the stored code."""
    app = _load(session, slug, with_bundle=True)
    _require_manage(session, current_user, app)
    if file is not None and file.filename:
        _apply_bundle(app, _process(file, _read_upload(file), "auto", start_command))
    backend = get_backend()
    if not backend.supports(app.kind):
        raise HTTPException(status_code=422, detail="This app type needs a Kubernetes cluster.")

    app.revision += 1
    app.replicas = 1
    app.updated_at = utcnow_naive()
    revision = app.revision
    try:
        backend.deploy(_spec(app), 1)
    except DeployError as exc:
        raise http_error(exc) from exc
    session.commit()
    _changed(slug)
    nosql.log_activity(current_user.id, "app_redeployed", slug=slug, revision=revision)
    return _serialize(session, app)


def _set_replicas(slug: str, replicas: int, user: User, session: Session) -> dict:
    app = _load(session, slug, with_bundle=True)
    _require_manage(session, user, app)
    app.replicas = replicas
    app.updated_at = utcnow_naive()
    try:
        get_backend().deploy(_spec(app), replicas)
    except DeployError as exc:
        raise http_error(exc) from exc
    session.commit()
    _changed(slug)
    nosql.log_activity(user.id, "app_started" if replicas else "app_stopped", slug=slug)
    return _serialize(session, app)


@router.post("/deployments/{slug}/stop")
def stop_deployment(slug: str, current_user: CurrentUser, session: DBSession):
    return _set_replicas(slug, 0, current_user, session)


@router.post("/deployments/{slug}/start")
def start_deployment(slug: str, current_user: CurrentUser, session: DBSession):
    return _set_replicas(slug, 1, current_user, session)


@router.delete("/deployments/{slug}", status_code=204)
def delete_deployment(
    slug: str, current_user: CurrentUser, session: DBSession, force: bool = False
):
    app = _load(session, slug)
    _require_manage(session, current_user, app)
    try:
        get_backend().delete(slug)
    except DeployError as exc:
        if not force:
            raise http_error(exc) from exc
        logger.warning("Forced delete of %s; cluster cleanup failed: %s", slug, exc)
    session.delete(app)
    session.commit()
    _changed(slug)
    nosql.log_activity(current_user.id, "app_deleted", slug=slug)


@router.get("/deployments/{slug}/logs")
def deployment_logs(
    slug: str,
    current_user: CurrentUser,
    session: DBSession,
    tail: Annotated[int, Query(ge=10, le=1000)] = 200,
):
    app = _load(session, slug)
    _require_manage(session, current_user, app)
    try:
        return {"slug": slug, "logs": get_backend().logs(slug, tail)}
    except DeployError as exc:
        raise http_error(exc) from exc


# ── /apps/<slug>/ ────────────────────────────────────────────────────────────

@apps_router.get("/apps/{slug}", include_in_schema=False)
def app_root(slug: str):
    if not SLUG_RE.fullmatch(slug):
        raise HTTPException(status_code=404, detail="App not found")
    return RedirectResponse(f"/apps/{slug}/", status_code=308)


@apps_router.api_route(
    "/apps/{slug}/{path:path}",
    methods=["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    include_in_schema=False,
)
async def app_proxy(slug: str, path: str, request: Request):
    return await proxy.proxy_request(request, slug, path)
