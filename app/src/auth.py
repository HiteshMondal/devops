"""Authentication utilities: password hashing, JWT and account security."""

import secrets
from datetime import datetime, timedelta, timezone

import jwt
from fastapi import Depends, HTTPException, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from passlib.context import CryptContext
from sqlalchemy.orm import Session

from .config import config
from .models import User, UserSecurity, utcnow_naive
from . import nosql

pwd_context = CryptContext(schemes=["bcrypt"], deprecated="auto")
bearer_scheme = HTTPBearer(auto_error=False)

JWT_ALGORITHM = "HS256"
JWT_EXPIRY = timedelta(hours=24)

MAX_FAILED_LOGINS = 5
LOCKOUT_FOR = timedelta(minutes=15)

# Used to perform a password verification even when the email doesn't exist.
DUMMY_HASH = pwd_context.hash("dummy-password-not-used-for-login")


def client_ip(request: Request) -> str:
    """Return the direct client IP address."""
    if request.client:
        return request.client.host
    return "unknown"


def hash_password(password: str) -> str:
    return pwd_context.hash(password)


def verify_password(plain_password: str, hashed_password: str) -> bool:
    return pwd_context.verify(plain_password, hashed_password)


def get_or_create_security(session: Session, user: User) -> UserSecurity:
    """Get or create the security record for a user."""
    security = session.get(UserSecurity, user.id)

    if security is None:
        security = UserSecurity(
            user_id=user.id,
            failed_logins=0,
            password_changed_at=utcnow_naive(),
        )
        session.add(security)
        session.flush()

    return security


def create_access_token(user_id: int, email: str) -> str:
    if not config.JWT_SECRET:
        raise HTTPException(
            status_code=500,
            detail="Authentication is not configured (JWT_SECRET missing).",
        )

    now = datetime.now(timezone.utc)

    payload = {
        "sub": str(user_id),
        "email": email,
        "iat": now,
        "exp": now + JWT_EXPIRY,
        "jti": secrets.token_urlsafe(16),
    }

    return jwt.encode(
        payload,
        config.JWT_SECRET,
        algorithm=JWT_ALGORITHM,
    )


def decode_access_token(token: str) -> dict | None:
    try:
        if not config.JWT_SECRET:
            return None

        return jwt.decode(
            token,
            config.JWT_SECRET,
            algorithms=[JWT_ALGORITHM],
        )
    except jwt.PyJWTError:
        return None


def make_get_current_user(db_session_dependency):

    def get_current_user(
        credentials: HTTPAuthorizationCredentials = Depends(bearer_scheme),
        session: Session = Depends(db_session_dependency),
    ) -> User:

        if credentials is None:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Not authenticated",
            )

        payload = decode_access_token(credentials.credentials)

        if payload is None:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid or expired token",
            )

        if nosql.is_token_revoked(payload.get("jti")):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Token has been revoked",
            )

        try:
            user_id = int(payload["sub"])
        except (KeyError, TypeError, ValueError):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid token",
            )

        user = session.get(User, user_id)

        if user is None:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="User no longer exists",
            )

        security = session.get(UserSecurity, user.id)

        if security and security.password_changed_at:
            issued_at = payload.get("iat")

            if issued_at is not None:
                changed_at = security.password_changed_at.replace(
                    tzinfo=timezone.utc
                ).timestamp()

                if int(issued_at) < int(changed_at):
                    raise HTTPException(
                        status_code=status.HTTP_401_UNAUTHORIZED,
                        detail="Token expired due to password change",
                    )

        return user

    return get_current_user