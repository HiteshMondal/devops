"""Used when no Kubernetes credentials exist (plain uvicorn, tests).

Static sites are served by the platform itself from the stored bundle, so the
whole upload -> list -> open flow still works. Python/Node need a cluster.
"""
from .types import AppRef, AppSpec, AppStatus, Backend, DeployError, Health


class SimulatedBackend(Backend):
    name = "simulated"

    def check(self) -> Health:
        return Health(True, "No Kubernetes credentials found in this pod; static sites are served by the platform itself.")

    def supports(self, kind: str) -> bool:
        return kind == "static"

    def deploy(self, spec: AppSpec, replicas: int) -> None:
        return None

    def delete(self, slug: str) -> None:
        return None

    def statuses(self, refs: list[AppRef]) -> dict[str, AppStatus]:
        out = {}
        for ref in refs:
            if ref.kind != "static":
                out[ref.slug] = AppStatus("unsupported", "Needs a Kubernetes cluster.")
            elif ref.replicas == 0:
                out[ref.slug] = AppStatus("stopped")
            else:
                out[ref.slug] = AppStatus("running", "Served directly by the platform (no cluster).")
        return out

    def logs(self, slug: str, tail: int) -> str:
        raise DeployError("Logs are only available on the Kubernetes backend.", 404)

    def target_url(self, slug: str) -> str | None:
        return None