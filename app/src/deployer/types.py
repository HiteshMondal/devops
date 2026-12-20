"""Plain data types and the backend interface shared by every deploy backend."""
from abc import ABC, abstractmethod
from dataclasses import dataclass


@dataclass(frozen=True)
class AppSpec:
    slug: str
    name: str
    kind: str            # static | python | node
    start_command: str   # "" for static sites
    revision: int
    sha256: str
    bundle: bytes        # normalized .tar.gz (see bundle.py)


@dataclass(frozen=True)
class AppRef:
    slug: str
    kind: str
    replicas: int


@dataclass(frozen=True)
class AppStatus:
    state: str           # running | deploying | failed | stopped | unsupported | unknown
    detail: str = ""


@dataclass(frozen=True)
class Health:
    ready: bool
    detail: str


class DeployError(Exception):
    """A backend problem whose message is safe to show to the user."""

    def __init__(self, message: str, status_code: int = 502):
        super().__init__(message)
        self.status_code = status_code


class Backend(ABC):
    name = "abstract"

    @abstractmethod
    def check(self) -> Health: ...

    @abstractmethod
    def supports(self, kind: str) -> bool: ...

    @abstractmethod
    def deploy(self, spec: AppSpec, replicas: int) -> None: ...

    @abstractmethod
    def delete(self, slug: str) -> None: ...

    @abstractmethod
    def statuses(self, refs: list[AppRef]) -> dict[str, AppStatus]: ...

    @abstractmethod
    def logs(self, slug: str, tail: int) -> str: ...

    @abstractmethod
    def target_url(self, slug: str) -> str | None:
        """Base URL the proxy forwards to, or None if the platform serves the app itself."""
