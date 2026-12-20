"""Account endpoints (same behaviour as before, minus the portfolio profile rows)."""
import time

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.security import HTTPAuthorizationCredentials
from pydantic import BaseModel, EmailStr, field_validator
from sqlalchemy import func
from sqlalchemy.exc import IntegrityError

from . import nosql
from .auth import (
    DUMMY_HASH,
    LOCKOUT_FOR,
    MAX_FAILED_LOGINS,
    bearer_scheme,
    client_ip,
    create_access_token,
    decode_access_token,
    get_or_create_security,
    hash_password,
    verify_password,
)
from .deps import CurrentUser, DBSession
from .models import User, UserSecurity, utcnow_naive
from .permissions import can_deploy, is_platform_admin

router = APIRouter(prefix="/api/v1/auth", tags=["auth"])


def validate_new_password(v: str) -> str:
    if len(v) < 8:
        raise ValueError("Password must be at least 8 characters")
    if len(v.encode("utf-8")) > 72:
        raise ValueError("Password must be 72 bytes or fewer")
    if not (any(c.isalpha() for c in v) and any(c.isdigit() for c in v)):
        raise ValueError("Password must contain at least one letter and one number")
    return v


class SignupIn(BaseModel):
    email: EmailStr
    password: str

    @field_validator("password")
    @classmethod
    def password_rules(cls, v: str) -> str:
        return validate_new_password(v)


class LoginIn(BaseModel):
    email: EmailStr
    password: str


class ChangePasswordIn(BaseModel):
    current_password: str
    new_password: str

    @field_validator("new_password")
    @classmethod
    def _rules(cls, v: str) -> str:
        return validate_new_password(v)


@router.post("/signup")
def signup(body: SignupIn, request: Request, session: DBSession):
    if nosql.hit_rate_limit(f"signup-ip:{client_ip(request)}", limit=10, window=3600):
        raise HTTPException(status_code=429, detail="Too many sign-ups from this address. Try later.")

    email = body.email.lower()
    if session.query(User).filter(func.lower(User.email) == email).first():
        raise HTTPException(status_code=409, detail="Email already registered")

    user = User(email=email, hashed_password=hash_password(body.password))
    session.add(user)
    try:
        session.flush()
        session.add(UserSecurity(user_id=user.id, password_changed_at=utcnow_naive()))
        session.flush()
    except IntegrityError:
        session.rollback()
        raise HTTPException(status_code=409, detail="Email already registered")

    user_id = user.id
    session.commit()   # durable BEFORE a token is handed out
    nosql.log_activity(user_id, "signup")
    return {"access_token": create_access_token(user_id, email), "token_type": "bearer"}


@router.post("/login")
def login(body: LoginIn, request: Request, session: DBSession):
    email = body.email.lower()
    if nosql.hit_rate_limit(f"login-ip:{client_ip(request)}", limit=30, window=900):
        raise HTTPException(status_code=429, detail="Too many attempts. Try again in 15 minutes.")
    rl_key = f"login:{email}"
    if nosql.hit_rate_limit(rl_key, limit=5, window=900):
        raise HTTPException(status_code=429, detail="Too many attempts. Try again in 15 minutes.")

    user = session.query(User).filter(func.lower(User.email) == email).first()
    sec = get_or_create_security(session, user) if user else None
    now = utcnow_naive()
    if sec and sec.locked_until and sec.locked_until > now:
        raise HTTPException(status_code=429, detail="Account temporarily locked. Try again later.")

    password_ok = verify_password(body.password, user.hashed_password if user else DUMMY_HASH)
    if user is None or not password_ok:
        if sec:
            sec.failed_logins += 1
            if sec.failed_logins >= MAX_FAILED_LOGINS:
                sec.locked_until = now + LOCKOUT_FOR
                sec.failed_logins = 0
            # MUST commit before raising: get_session() rolls back on any exception.
            session.commit()
        raise HTTPException(status_code=401, detail="Invalid email or password")

    sec.failed_logins = 0
    sec.locked_until = None
    sec.last_login_at = now
    user_id, user_email = user.id, user.email
    session.commit()
    nosql.reset_rate_limit(rl_key)
    nosql.log_activity(user_id, "login")
    return {"access_token": create_access_token(user_id, user_email), "token_type": "bearer"}

@router.post("/logout", status_code=204)
def logout(
    current_user: CurrentUser,
    credentials: HTTPAuthorizationCredentials = Depends(bearer_scheme),
):
    payload = decode_access_token(credentials.credentials) or {}
    if payload.get("jti") and payload.get("exp"):
        nosql.revoke_token(payload["jti"], max(int(payload["exp"] - time.time()), 1))
    nosql.log_activity(current_user.id, "logout")


@router.get("/me")
def me(current_user: CurrentUser, session: DBSession):
    return {
        "id": current_user.id,
        "email": current_user.email,
        "is_admin": is_platform_admin(session, current_user),
        "can_deploy": can_deploy(session, current_user),
    }


@router.post("/change-password")
def change_password(body: ChangePasswordIn, current_user: CurrentUser, session: DBSession):
    if not verify_password(body.current_password, current_user.hashed_password):
        raise HTTPException(status_code=403, detail="Current password is incorrect")
    current_user.hashed_password = hash_password(body.new_password)
    get_or_create_security(session, current_user).password_changed_at = utcnow_naive()
    uid, email = current_user.id, current_user.email
    session.commit()   # every older token (all devices) is now invalid
    nosql.log_activity(uid, "password_changed")
    return {"access_token": create_access_token(uid, email), "token_type": "bearer"}


@router.post("/logout-all", status_code=204)
def logout_all(current_user: CurrentUser, session: DBSession):
    uid = current_user.id
    get_or_create_security(session, current_user).password_changed_at = utcnow_naive()
    session.commit()
    nosql.log_activity(uid, "logout_all")