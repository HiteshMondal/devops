"""Deploy backends. `get_backend()` picks Kubernetes when running in a cluster."""
import logging
import os
from pathlib import Path

from ..config import config
from .types import Backend

logger = logging.getLogger("uvicorn.error")
_TOKEN = Path("/var/run/secrets/kubernetes.io/serviceaccount/token")
_backend: Backend | None = None


def _in_cluster() -> bool:
    return bool(os.environ.get("KUBERNETES_SERVICE_HOST")) and _TOKEN.exists()


def get_backend() -> Backend:
    global _backend
    if _backend is None:
        choice = config.DEPLOYER_BACKEND.lower()
        if choice == "kubernetes" or (choice == "auto" and _in_cluster()):
            from .k8s import KubernetesBackend
            _backend = KubernetesBackend()
        else:
            from .simulated import SimulatedBackend
            _backend = SimulatedBackend()
        logger.info("Deploy backend: %s", _backend.name)
    return _backend


def set_backend(backend: Backend | None) -> None:
    """Swap the backend (tests)."""
    global _backend
    _backend = backend
