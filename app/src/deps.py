"""Shared FastAPI dependencies."""
from typing import Annotated

from fastapi import Depends, HTTPException, Query
from fastapi.security import HTTPAuthorizationCredentials
from sqlalchemy.orm import Session

from .auth import bearer_scheme, make_get_current_user
from .database import get_session
from .models import User


def db_session():
    with get_session() as session:
        yield session


DBSession = Annotated[Session, Depends(db_session)]

get_current_user = make_get_current_user(db_session)
CurrentUser = Annotated[User, Depends(get_current_user)]


def optional_user(
    session: DBSession,
    credentials: HTTPAuthorizationCredentials | None = Depends(bearer_scheme),
) -> User | None:
    if credentials is None:
        return None
    try:
        return get_current_user(credentials, session)
    except HTTPException:
        return None


OptionalUser = Annotated[User | None, Depends(optional_user)]

PageParam = Annotated[int, Query(ge=1, description="1-indexed page number")]
PageSizeParam = Annotated[int, Query(ge=1, le=100, description="Items per page (max 100)")]
