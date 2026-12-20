"""Who may deploy / manage.

Admin   = ADMIN_EMAILS if set, otherwise the first registered user.
Deploy  = admins + DEPLOYER_ALLOWED_EMAILS.
Manage  = the app's owner, or an admin.
"""
from sqlalchemy import func
from sqlalchemy.orm import Session

from .config import config
from .models import DeployedApp, User


def _emails(csv: str) -> set[str]:
    return {e.strip().lower() for e in csv.split(",") if e.strip()}


def is_platform_admin(session: Session, user: User) -> bool:
    admins = _emails(config.ADMIN_EMAILS)
    if admins:
        return user.email.lower() in admins
    first_id = session.query(func.min(User.id)).scalar()
    return user.id == first_id


def can_deploy(session: Session, user: User) -> bool:
    return is_platform_admin(session, user) or user.email.lower() in _emails(
        config.DEPLOYER_ALLOWED_EMAILS
    )


def can_manage(session: Session, user: User, app: DeployedApp) -> bool:
    return app.owner_id == user.id or is_platform_admin(session, user)
