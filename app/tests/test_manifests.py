import base64

from src.deployer import manifests as m
from src.deployer.k8s import derive_status
from src.deployer.types import AppSpec


def _spec(kind="static", cmd=""):
    return AppSpec("demo", "Demo", kind, cmd, 3, "a" * 64, b"bundle-bytes")


def _by_kind(spec, replicas=1):
    return {obj["kind"]: (path, obj) for path, obj in m.build_resources(spec, replicas)}


def _dep(desired=1, ready=1, updated=1, total=1, conditions=None):
    return {"metadata": {"generation": 1}, "spec": {"replicas": desired},
            "status": {"readyReplicas": ready, "updatedReplicas": updated, "replicas": total,
                       "observedGeneration": 1, "conditions": conditions or []}}


def test_resources_and_names():
    res = _by_kind(_spec())
    assert set(res) == {"ConfigMap", "Deployment", "Service"}
    assert res["Deployment"][0] == "/apis/apps/v1/namespaces/user-apps/deployments/app-demo"
    assert base64.b64decode(res["ConfigMap"][1]["binaryData"]["bundle.tar.gz"]) == b"bundle-bytes"


def test_pod_is_locked_down_and_runs_start_command():
    pod = _by_kind(_spec("python", "python main.py"))["Deployment"][1]["spec"]["template"]["spec"]
    assert pod["automountServiceAccountToken"] is False
    assert pod["securityContext"]["runAsNonRoot"] is True
    assert pod["containers"][0]["command"] == ["sh", "-c", "python main.py"]
    assert "pip install" in pod["initContainers"][0]["command"][2]


def test_prepare_scripts_per_kind():
    def script(kind):
        pod = _by_kind(_spec(kind, "x"))["Deployment"][1]["spec"]["template"]["spec"]
        return pod["initContainers"][0]["command"][2]
    assert "pip" not in script("static") and "npm" not in script("static")
    assert "npm install" in script("node")


def test_stopped_app_has_zero_replicas():
    assert _by_kind(_spec(), 0)["Deployment"][1]["spec"]["replicas"] == 0


def test_derive_status():
    crash = {"status": {"containerStatuses": [{"name": "app", "state": {"waiting": {"reason": "CrashLoopBackOff"}}}]}}
    assert derive_status(_dep(), []).state == "running"
    assert derive_status(_dep(desired=0), []).state == "stopped"
    assert derive_status(_dep(ready=0), []).state == "deploying"
    assert derive_status(_dep(ready=0), [crash]).state == "failed"