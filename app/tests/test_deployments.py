import io
import zipfile

import pytest

from src import deployments, proxy
from src.config import config

PW = "password123"


@pytest.fixture(autouse=True)
def _fresh_caches():
    deployments.invalidate()
    proxy.forget()
    yield
    deployments.invalidate()
    proxy.forget()


def _signup(client, email):
    r = client.post("/api/v1/auth/signup", json={"email": email, "password": PW})
    assert r.status_code == 200
    return {"Authorization": f"Bearer {r.json()['access_token']}"}


def _deploy(client, headers, name="Demo Site", filename="index.html", content=b"<h1>hi</h1>", **fields):
    return client.post(
        "/api/v1/deployments",
        data={"name": name, **fields},
        files={"file": (filename, content, "application/octet-stream")},
        headers=headers,
    )


def _zip(files):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for n, c in files.items():
            zf.writestr(n, c)
    return buf.getvalue()


def test_catalog_is_public_and_empty(client):
    body = client.get("/api/v1/deployments").json()
    assert body["items"] == [] and body["total"] == 0


def test_deploy_requires_auth(client):
    assert _deploy(client, {}).status_code == 401


def test_first_user_deploys_and_opens_static_site(client):
    a = _signup(client, "owner@example.com")
    r = _deploy(client, a)
    assert r.status_code == 201
    body = r.json()
    assert body["slug"] == "demo-site" and body["status"] == "running"
    assert body["open_url"] == "/apps/demo-site/"

    page = client.get("/apps/demo-site/")
    assert page.status_code == 200 and b"<h1>hi</h1>" in page.content
    assert "sandbox" in page.headers["content-security-policy"]
    assert client.get("/apps/demo-site/nope.js").status_code == 404

    listing = client.get("/api/v1/deployments").json()
    assert listing["total"] == 1 and listing["items"][0]["owner"] == "owner"


def test_second_user_cannot_deploy_or_manage(client):
    a = _signup(client, "owner@example.com")
    b = _signup(client, "other@example.com")
    assert _deploy(client, b).status_code == 403
    assert _deploy(client, a).status_code == 201
    assert client.delete("/api/v1/deployments/demo-site", headers=b).status_code == 403
    assert client.get("/api/v1/deployments/demo-site/logs", headers=b).status_code == 403


def test_duplicate_slug_conflicts(client):
    a = _signup(client, "owner@example.com")
    assert _deploy(client, a).status_code == 201
    assert _deploy(client, a).status_code == 409


def test_python_rejected_without_cluster(client):
    a = _signup(client, "owner@example.com")
    r = _deploy(client, a, name="API", filename="api.zip", content=_zip({"main.py": b"print(1)"}))
    assert r.status_code == 422 and "cluster" in r.json()["detail"]


def test_redeploy_replaces_content(client):
    a = _signup(client, "owner@example.com")
    _deploy(client, a)
    r = client.post(
        "/api/v1/deployments/demo-site/redeploy",
        files={"file": ("index.html", b"<h1>v2</h1>", "text/html")},
        headers=a,
    )
    assert r.status_code == 200 and r.json()["revision"] == 2
    assert b"v2" in client.get("/apps/demo-site/").content


def test_stop_and_start(client):
    a = _signup(client, "owner@example.com")
    _deploy(client, a)
    assert client.post("/api/v1/deployments/demo-site/stop", headers=a).json()["status"] == "stopped"
    assert client.get("/apps/demo-site/").status_code == 503
    assert client.post("/api/v1/deployments/demo-site/start", headers=a).json()["status"] == "running"
    assert client.get("/apps/demo-site/").status_code == 200


def test_delete_removes_app(client):
    a = _signup(client, "owner@example.com")
    _deploy(client, a)
    assert client.delete("/api/v1/deployments/demo-site", headers=a).status_code == 204
    assert client.get("/api/v1/deployments/demo-site").status_code == 404
    assert client.get("/apps/demo-site/").status_code == 404


def test_upload_limit(client, monkeypatch):
    monkeypatch.setattr(config, "DEPLOYER_MAX_UPLOAD_BYTES", 10)
    a = _signup(client, "owner@example.com")
    assert _deploy(client, a).status_code == 413


def test_platform_info(client):
    body = client.get("/api/v1/platform").json()
    assert body["backend"] == "simulated" and body["ready"] is True and body["kinds"] == ["static"]


def test_rewrite_root_paths():
    out = proxy.rewrite_root_paths('<a href="/x"><img src=\'/i.png\'><a href="//cdn/y"><a href="rel">', "/apps/s")
    assert 'href="/apps/s/x"' in out and "src='/apps/s/i.png'" in out
    assert 'href="//cdn/y"' in out and 'href="rel"' in out