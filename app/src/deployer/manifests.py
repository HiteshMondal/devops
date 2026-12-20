"""Pure functions: AppSpec -> Kubernetes objects. No I/O, so they are easy to test."""
import base64

from ..config import config
from .types import AppSpec

MANAGER = "devops-platform-deployer"
LABEL_MANAGED = "app.kubernetes.io/managed-by"
LABEL_SLUG = "platform.deploy/slug"
SELECTOR = f"{LABEL_MANAGED}={MANAGER}"
PORT = 8080

_UNPACK = "tar -xzof /bundle/bundle.tar.gz -C /work"
_PREPARE = {
    "static": f"set -e\n{_UNPACK}\n",
    "python": (
        f"set -e\n{_UNPACK}\n"
        "if [ -f /work/requirements.txt ]; then\n"
        "  pip install --no-cache-dir --disable-pip-version-check "
        "--target /work/.deps -r /work/requirements.txt\n"
        "fi\n"
    ),
    "node": (
        f"set -e\n{_UNPACK}\ncd /work\n"
        "if [ -f package.json ]; then\n"
        "  npm install --omit=dev --no-audit --no-fund --loglevel=error\n"
        "fi\n"
    ),
}

_CONTAINER_SECURITY = {
    "allowPrivilegeEscalation": False,
    "readOnlyRootFilesystem": True,
    "capabilities": {
        "drop": ["ALL"]
    },
    "seccompProfile": {
        "type": "RuntimeDefault"
    },
}


def resource_name(slug: str) -> str:
    return f"app-{slug}"


def service_host(slug: str) -> str:
    return f"{resource_name(slug)}.{config.DEPLOYER_NAMESPACE}.svc"   # resolved via the pod's search domains


def _image(kind: str) -> str:
    return {
        "static": config.DEPLOYER_IMAGE_STATIC,
        "python": config.DEPLOYER_IMAGE_PYTHON,
        "node": config.DEPLOYER_IMAGE_NODE,
    }[kind]


def _main_container(spec: AppSpec) -> dict:
    env = [{"name": "PORT", "value": str(PORT)}, {"name": "HOME", "value": "/tmp"}]
    if spec.kind == "python":
        env += [
            {"name": "PYTHONUNBUFFERED", "value": "1"},
            {"name": "PYTHONPATH", "value": "/app/.deps"},
            {"name": "PATH", "value": "/app/.deps/bin:/usr/local/bin:/usr/local/sbin:/usr/sbin:/usr/bin:/sbin:/bin"},
        ]
    elif spec.kind == "node":
        env += [
            {"name": "NODE_ENV", "value": "production"},
            {"name": "npm_config_cache", "value": "/tmp/.npm"},
        ]

    container = {
        "name": "app",
        "image": _image(spec.kind),
        "ports": [{"name": "http", "containerPort": PORT, "protocol": "TCP"}],
        "resources": {
            "requests": {"cpu": config.DEPLOYER_CPU_REQUEST, "memory": config.DEPLOYER_MEMORY_REQUEST},
            "limits": {"cpu": config.DEPLOYER_CPU_LIMIT, "memory": config.DEPLOYER_MEMORY_LIMIT},
        },
        "securityContext": _CONTAINER_SECURITY,
        "readinessProbe": {"tcpSocket": {"port": "http"}, "periodSeconds": 5, "failureThreshold": 6},
        "livenessProbe": {
            "tcpSocket": {"port": "http"},
            "initialDelaySeconds": 20, "periodSeconds": 20, "failureThreshold": 5,
        },
    }
    if spec.kind == "static":
        container["volumeMounts"] = [
            {"name": "app", "mountPath": "/usr/share/nginx/html"},
            {"name": "tmp", "mountPath": "/tmp"},
        ]
    else:
        container["env"] = env
        container["command"] = ["sh", "-c", spec.start_command]
        container["workingDir"] = "/app"
        container["volumeMounts"] = [
            {"name": "app", "mountPath": "/app"},
            {"name": "tmp", "mountPath": "/tmp"},
        ]
    return container


def _prepare_container(spec: AppSpec) -> dict:
    return {
        "name": "prepare",
        "image": _image(spec.kind),
        "command": ["sh", "-c", _PREPARE[spec.kind]],
        "env": [
            {"name": "HOME", "value": "/tmp"},
            {"name": "npm_config_cache", "value": "/tmp/.npm"},
            {"name": "NPM_CONFIG_UPDATE_NOTIFIER", "value": "false"},
        ],
        "resources": {
            "requests": {"cpu": "50m", "memory": "64Mi"},
            "limits": {"cpu": "500m", "memory": "512Mi"},
        },
        "securityContext": _CONTAINER_SECURITY,
        "volumeMounts": [
            {"name": "bundle", "mountPath": "/bundle", "readOnly": True},
            {"name": "app", "mountPath": "/work"},
            {"name": "tmp", "mountPath": "/tmp"},
        ],
    }


def build_resources(spec: AppSpec, replicas: int = 1) -> list[tuple[str, dict]]:
    """[(api_path, object)] to server-side-apply, in a safe order."""
    ns = config.DEPLOYER_NAMESPACE
    name = resource_name(spec.slug)
    labels = {
        "app.kubernetes.io/name": name,
        "app.kubernetes.io/part-of": "deploy-hub",
        LABEL_MANAGED: MANAGER,
        LABEL_SLUG: spec.slug,
    }

    def meta(object_name: str) -> dict:
        return {"name": object_name, "namespace": ns, "labels": labels}

    configmap = {
        "apiVersion": "v1",
        "kind": "ConfigMap",
        "metadata": meta(f"{name}-src"),
        "binaryData": {"bundle.tar.gz": base64.b64encode(spec.bundle).decode("ascii")},
    }
    deployment = {
        "apiVersion": "apps/v1",
        "kind": "Deployment",
        "metadata": meta(name),
        "spec": {
            "replicas": replicas,
            "revisionHistoryLimit": 2,
            "selector": {"matchLabels": {LABEL_SLUG: spec.slug}},
            "template": {
                "metadata": {
                    "labels": labels,
                    "annotations": {
                        "platform.deploy/revision": str(spec.revision),
                        "platform.deploy/bundle-sha256": spec.sha256[:16],
                    },
                },
                "spec": {
                    # Uploaded code never gets credentials for the Kubernetes API.
                    "automountServiceAccountToken": False,
                    "enableServiceLinks": False,
                    "terminationGracePeriodSeconds": 10,
                    "securityContext": {
                        "runAsNonRoot": True,
                        "runAsUser": 1000,
                        "runAsGroup": 1000,
                        "fsGroup": 1000,
                        "seccompProfile": {"type": "RuntimeDefault"},
                    },
                    "initContainers": [_prepare_container(spec)],
                    "containers": [_main_container(spec)],
                    "volumes": [
                        {"name": "bundle", "configMap": {"name": f"{name}-src", "defaultMode": 0o444}},
                        {"name": "app", "emptyDir": {"sizeLimit": "512Mi"}},
                        {"name": "tmp", "emptyDir": {"sizeLimit": "128Mi"}},
                    ],
                },
            },
        },
    }
    service = {
        "apiVersion": "v1",
        "kind": "Service",
        "metadata": meta(name),
        "spec": {
            "type": "ClusterIP",
            "selector": {LABEL_SLUG: spec.slug},
            "ports": [{"name": "http", "port": 80, "targetPort": "http", "protocol": "TCP"}],
        },
    }
    return [
        (f"/api/v1/namespaces/{ns}/configmaps/{name}-src", configmap),
        (f"/apis/apps/v1/namespaces/{ns}/deployments/{name}", deployment),
        (f"/api/v1/namespaces/{ns}/services/{name}", service),
    ]


def delete_paths(slug: str) -> list[str]:
    ns = config.DEPLOYER_NAMESPACE
    name = resource_name(slug)
    return [
        f"/api/v1/namespaces/{ns}/services/{name}",
        f"/apis/apps/v1/namespaces/{ns}/deployments/{name}",
        f"/api/v1/namespaces/{ns}/configmaps/{name}-src",
    ]