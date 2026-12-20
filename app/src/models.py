"""ORM models.

users / user_security are unchanged (existing accounts keep working).
deployed_apps is new. The old portfolio tables are no longer mapped; they stay
in the database untouched and can be dropped manually whenever you like.
"""
from datetime import UTC, datetime

from sqlalchemy import DateTime, ForeignKey, Integer, LargeBinary, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from .database import Base


def utcnow_naive() -> datetime:
    """Naive UTC, matching how DateTime columns come back from SQLite/Postgres."""
    return datetime.now(UTC).replace(tzinfo=None)


class User(Base):
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    email: Mapped[str] = mapped_column(String(255), unique=True, index=True)
    hashed_password: Mapped[str] = mapped_column(String(255))
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=lambda: datetime.now(UTC)
    )


class UserSecurity(Base):
    """1:1 with users. DB-backed lockout so security doesn't depend on Redis."""
    __tablename__ = "user_security"

    user_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    failed_logins: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    locked_until: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    last_login_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    # Tokens issued before this moment are rejected (change password / logout-all)
    password_changed_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow_naive)


class DeployedApp(Base):
    __tablename__ = "deployed_apps"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    slug: Mapped[str] = mapped_column(String(40), unique=True, index=True)
    name: Mapped[str] = mapped_column(String(100))
    description: Mapped[str] = mapped_column(Text, default="")
    kind: Mapped[str] = mapped_column(String(10))            # static | python | node
    start_command: Mapped[str] = mapped_column(String(300), default="")
    owner_id: Mapped[int] = mapped_column(Integer, ForeignKey("users.id"), index=True)
    revision: Mapped[int] = mapped_column(Integer, default=1)
    replicas: Mapped[int] = mapped_column(Integer, default=1)  # 0 = stopped
    size_bytes: Mapped[int] = mapped_column(Integer, default=0)
    file_count: Mapped[int] = mapped_column(Integer, default=0)
    bundle_sha256: Mapped[str] = mapped_column(String(64), default="")
    # Normalized .tar.gz of the uploaded code. Deferred: list queries never load it.
    bundle: Mapped[bytes] = mapped_column(LargeBinary, deferred=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow_naive)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow_naive)
