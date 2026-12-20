"""Minimal Kubernetes API client (httpx) and the Kubernetes deploy backend."""
import json
import os
import ssl
from collections import defaultdict
from pathlib import Path

import httpx

from ..config import config
from . import manifests as m
from .types import AppRef, AppSpec, AppStatus, Backend, DeployError, Health

SA_DIR = Path("/var/run/secrets/kubernetes.io/serviceaccount")
_RBAC_HINT = "Apply app/k8s/deployer-rbac.yaml once so this app may manage namespace '{ns}'."
_FAILURE_REASONS = {
    "CrashLoopBackOff", "ImagePullBackOff", "ErrImagePull", "InvalidImageName",
    "CreateContainerConfigError", "CreateContainerError", "RunContainerError",
}


class KubeClient:
    def __init__(self, transport: httpx.BaseTransport | None = None):
        host = os.environ.get("KUBERNETES_SERVICE_HOST", "kubernetes.default.svc")
        port = os.environ.get("KUBERNETES_SERVICE_PORT", "443")
        if ":" in host:
            host = f"[{host}]"
        ca = SA_DIR / "ca.crt"
        verify = ssl.create_default_context(cafile=str(ca)) if ca.exists() else True
        self._http = httpx.Client(
            base_url=f"https://{host}:{port}",
            verify=verify,
            timeout=httpx.Timeout(15.0, connect=5.0),
            transport=transport,
        )

    @staticmethod
    def _token() -> str:
        try:
            return (SA_DIR / "token").read_text().strip()   # rotated by kubelet: re-read each time
        except OSError as exc:
            raise DeployError(
                "This pod has no Kubernetes service-account token, so it cannot deploy.", 503
            ) from exc

    def request(self, method: str, path: str, *, ok=(200, 201, 202),
                content_type: str | None = None, **kwargs) -> httpx.Response:
        headers = {"Authorization": f"Bearer {self._token()}", "Accept": "application/json"}
        if content_type:
            headers["Content-Type"] = content_type
        try:
            resp = self._http.request(method, path, headers=headers, **kwargs)
        except httpx.HTTPError as exc:
            raise DeployError(f"Cannot reach the Kubernetes API: {exc}", 503) from exc
        if resp.status_code in ok:
            return resp
        raise self._error(resp)

    @staticmethod
    def _error(resp: httpx.Response) -> DeployError:
        try:
            message = resp.json().get("message") or resp.text
        except ValueError:
            message = resp.text
        message = (message or "").strip()[:300]
        ns = config.DEPLOYER_NAMESPACE
        if resp.status_code in (401, 403):
            return DeployError(f"Kubernetes refused the request ({message}). " + _RBAC_HINT.format(ns=ns), 503)
        if resp.status_code == 404 and 'namespaces "' in message:
            return DeployError(f"Namespace '{ns}' does not exist. Apply app/k8s/deployer-rbac.yaml once to create it.", 503)
        return DeployError(f"Kubernetes API error {resp.status_code}: {message}", 502)

    def apply(self, path: str, obj: dict) -> None:
        """Server-side apply: creates or updates in one call."""
        self.request(
            "PATCH", path,
            params={"fieldManager": m.MANAGER, "force": "true"},
            content=json.dumps(obj),
            content_type="application/apply-patch+yaml",
        )

    def delete(self, path: str) -> None:
        self.request("DELETE", path, params={"propagationPolicy": "Background"}, ok=(200, 202, 404))

    def get_json(self, path: str, **params) -> dict:
        return self.request("GET", path, params=params or None).json()


def _pod_problem(pods: list[dict]) -> str:
    for pod in pods:
        status = pod.get("status") or {}
        statuses = (status.get("initContainerStatuses") or []) + (status.get("containerStatuses") or [])
        for cs in statuses:
            state = cs.get("state") or {}
            waiting = state.get("waiting") or {}
            if waiting.get("reason") in _FAILURE_REASONS:
                return f"{cs.get('name')}: {waiting['reason']}"
            done = state.get("terminated") or {}
            if cs.get("name") == "prepare" and done.get("exitCode", 0) != 0:
                return f"prepare step failed (exit code {done['exitCode']})"
    return ""


def derive_status(dep: dict, pods: list[dict]) -> AppStatus:
    spec = dep.get("spec") or {}
    status = dep.get("status") or {}
    desired = spec.get("replicas", 1)
    if desired == 0:
        return AppStatus("stopped")
    ready = status.get("readyReplicas") or 0
    updated = status.get("updatedReplicas") or 0
    total = status.get("replicas") or 0
    fresh = (status.get("observedGeneration") or 0) >= ((dep.get("metadata") or {}).get("generation") or 0)
    if fresh and ready >= desired and updated >= desired and total <= desired:
        return AppStatus("running")
    problem = _pod_problem(pods)
    if problem:
        return AppStatus("failed", f"{problem}. Open Logs for details.")
    for cond in status.get("conditions") or []:
        if cond.get("type") == "Progressing" and cond.get("reason") == "ProgressDeadlineExceeded":
            return AppStatus("failed", "Rollout timed out. Open Logs for details.")
    return AppStatus("deploying", "Starting up…")


class KubernetesBackend(Backend):
    name = "kubernetes"

    def __init__(self, client: KubeClient | None = None):
        self._kube = client or KubeClient()

    def check(self) -> Health:
        ns = config.DEPLOYER_NAMESPACE
        try:
            self._kube.get_json(f"/apis/apps/v1/namespaces/{ns}/deployments", limit=1)
        except DeployError as exc:
            return Health(False, str(exc))
        return Health(True, f"Connected; deploying into namespace '{ns}'.")

    def supports(self, kind: str) -> bool:
        return True

    def deploy(self, spec: AppSpec, replicas: int) -> None:
        for path, obj in m.build_resources(spec, replicas):
            self._kube.apply(path, obj)

    def delete(self, slug: str) -> None:
        for path in m.delete_paths(slug):
            self._kube.delete(path)

    def _pods(self, slug: str | None = None) -> list[dict]:
        selector = m.SELECTOR + (f",{m.LABEL_SLUG}={slug}" if slug else "")
        ns = config.DEPLOYER_NAMESPACE
        return self._kube.get_json(f"/api/v1/namespaces/{ns}/pods", labelSelector=selector).get("items", [])

    def statuses(self, refs: list[AppRef]) -> dict[str, AppStatus]:
        ns = config.DEPLOYER_NAMESPACE
        try:
            deployments = self._kube.get_json(
                f"/apis/apps/v1/namespaces/{ns}/deployments", labelSelector=m.SELECTOR
            ).get("items", [])
            pods = self._pods()
        except DeployError as exc:
            return {r.slug: AppStatus("unknown", str(exc)) for r in refs}
        by_slug = {d["metadata"].get("labels", {}).get(m.LABEL_SLUG): d for d in deployments}
        pods_by_slug: dict[str, list[dict]] = defaultdict(list)
        for pod in pods:
            pods_by_slug[pod["metadata"].get("labels", {}).get(m.LABEL_SLUG)].append(pod)
        out = {}
        for ref in refs:
            dep = by_slug.get(ref.slug)
            out[ref.slug] = (
                derive_status(dep, pods_by_slug[ref.slug])
                if dep else AppStatus("unknown", "Not found in the cluster. Use Restart to recreate it.")
            )
        return out

    def logs(self, slug: str, tail: int) -> str:
        pods = self._pods(slug)
        if not pods:
            raise DeployError("No running pod for this app (is it stopped?).", 404)
        pod = max(pods, key=lambda p: p["metadata"].get("creationTimestamp", ""))
        ns, pod_name = config.DEPLOYER_NAMESPACE, pod["metadata"]["name"]
        parts = []
        for container in ("prepare", "app"):
            resp = self._kube.request(
                "GET", f"/api/v1/namespaces/{ns}/pods/{pod_name}/log",
                params={"container": container, "tailLines": tail}, ok=(200, 400),
            )
            if resp.status_code == 200 and resp.text.strip():
                parts.append(f"===== {container} =====\n{resp.text}")
        return "\n".join(parts) or "(no log output yet)"

    def target_url(self, slug: str) -> str | None:
        return f"http://{m.service_host(slug)}:80"