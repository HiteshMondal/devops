"""Environment-driven configuration.

Reads the exact variable names defined in `.env` and injected at runtime by
`platform/deployment/kubernetes/deploy_kubernetes.sh` (ConfigMap `devops-app-config`
and Secret `devops-app-secrets`). These names are a shared contract with the
rest of the platform.
"""
import os


def _str(name: str, default: str = "") -> str:
    return os.environ.get(name, default)


def _int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, default))
    except ValueError:
        return default

def _bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    return default if raw is None else raw.strip().lower() in ("1", "true", "yes", "on")


class Config:
    # Application
    APP_NAME = _str("APP_NAME", "devops-app")
    APP_ENV = _str("APP_ENV", "local")
    APP_PORT = _int("APP_PORT", 8000)
    LOG_LEVEL = _str("LOG_LEVEL", "info")

    # Database
    DB_HOST = _str("DB_HOST", "localhost")
    DB_PORT = _int("DB_PORT", 5432)
    DB_NAME = _str("DB_NAME", "devopsdb")
    DB_USERNAME = _str("DB_USERNAME", "devops")
    DB_PASSWORD = _str("DB_PASSWORD", "")
    DB_SQLITE_PATH = _str("DB_SQLITE_PATH", "/app/data/app.db")

    # Circuit breaker — already present in devops-app-config, previously unused
    CB_FAILURE_THRESHOLD = _int("CB_FAILURE_THRESHOLD", 5)
    CB_RESET_SECONDS = _int("CB_RESET_SECONDS", 30)

    # Secrets
    JWT_SECRET = _str("JWT_SECRET", "")
    API_KEY = _str("API_KEY", "")
    SESSION_SECRET = _str("SESSION_SECRET", "")

    # ── Deploy Hub (every value is optional; defaults work with no new env vars) ──
    DEPLOYER_BACKEND = _str("DEPLOYER_BACKEND", "auto")        # auto | kubernetes | simulated
    DEPLOYER_NAMESPACE = _str("DEPLOYER_NAMESPACE", "user-apps")
    DEPLOYER_ALLOWED_EMAILS = _str("DEPLOYER_ALLOWED_EMAILS", "")   # extra people allowed to deploy
    ADMIN_EMAILS = _str("ADMIN_EMAILS", "")   # comma-separated; empty = first registered user is admin
    DEPLOYER_SANDBOX = _bool("DEPLOYER_SANDBOX", True)
    DEPLOYER_MAX_APPS = _int("DEPLOYER_MAX_APPS", 20)
    # ingress-nginx rejects bodies > 1 MiB by default, hence the upload cap
    DEPLOYER_MAX_UPLOAD_BYTES = _int("DEPLOYER_MAX_UPLOAD_BYTES", 1_000_000)
    # the bundle lives in a ConfigMap (hard limit 1 MiB)
    DEPLOYER_MAX_BUNDLE_BYTES = _int("DEPLOYER_MAX_BUNDLE_BYTES", 786_432)
    DEPLOYER_MAX_UNPACKED_BYTES = _int("DEPLOYER_MAX_UNPACKED_BYTES", 20 * 1024 * 1024)
    DEPLOYER_MAX_FILES = _int("DEPLOYER_MAX_FILES", 2000)
    DEPLOYER_IMAGE_STATIC = _str("DEPLOYER_IMAGE_STATIC", "nginxinc/nginx-unprivileged:1.27-alpine")
    DEPLOYER_IMAGE_PYTHON = _str("DEPLOYER_IMAGE_PYTHON", "python:3.12-slim")
    DEPLOYER_IMAGE_NODE = _str("DEPLOYER_IMAGE_NODE", "node:22-alpine")
    DEPLOYER_CPU_REQUEST = _str("DEPLOYER_CPU_REQUEST", "20m")
    DEPLOYER_CPU_LIMIT = _str("DEPLOYER_CPU_LIMIT", "250m")
    DEPLOYER_MEMORY_REQUEST = _str("DEPLOYER_MEMORY_REQUEST", "64Mi")
    DEPLOYER_MEMORY_LIMIT = _str("DEPLOYER_MEMORY_LIMIT", "256Mi")

config = Config()
