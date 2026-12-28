import io

import pytest

pytest.importorskip("flask")

from app import create_app  # noqa: E402
from app.services.ingestion import IngestionService  # noqa: E402
from tests.conftest import FakeES  # noqa: E402


@pytest.fixture
def client(store, tmp_path):
    es = FakeES([(1000, 0)])
    ingestion = IngestionService(store, es, str(tmp_path), max_bytes=1024 * 1024, timeout=5,
                                 poll_interval=0, spawn=lambda fn, *a: None, sleep=lambda s: None)
    services = {"files": store, "ingestion": ingestion,
                "health": lambda: {"elasticsearch": True, "mongodb": True, "redis": "Connection refused"}}
    app = create_app({"TESTING": True, "LOGIN_DISABLED": True, "CONNECT_BACKENDS": False, "SOCKETIO_ASYNC_MODE": "threading",
                      "UPLOAD_DIR": str(tmp_path), "MAX_CONTENT_LENGTH": 2 * 1024 * 1024}, services=services)
    return app.test_client()


def post_file(client, name, content: bytes):
    return client.post("/upload", data={"file": (io.BytesIO(content), name)}, content_type="multipart/form-data")


def test_health_reports_degraded_backend(client):
    r = client.get("/health")
    assert r.status_code == 503
    assert r.json["backends"]["redis"].startswith("down")
    assert r.headers["X-Trace-Id"]


def test_home_without_kpi_service(client):
    assert client.get("/").status_code == 200


def test_pages_render(client):
    for url in ("/", "/upload", "/files", "/files?status=done&sort=size_bytes&order=asc&from=2026-01-01"):
        assert client.get(url).status_code == 200, url


def test_404_page(client):
    r = client.get("/nope")
    assert r.status_code == 404 and b"404" in r.data


def test_upload_flow(client, samples):
    r = post_file(client, "mixed_95_5.csv", (samples / "mixed_95_5.csv").read_bytes())
    assert r.status_code == 201
    f = r.json["file"]
    assert (f["expected_valid"], f["expected_invalid"]) == (95, 5)
    assert len(f["preview"]) == 10

    r = client.post(f"/upload/{f['file_id']}/confirm", json={})
    assert r.status_code == 202 and r.json["file"]["status"] == "processing"
    assert client.get(f"/upload/{f['file_id']}/status").json["file"]["status"] == "processing"
    assert client.get("/upload/recent").json["files"][0]["file_id"] == f["file_id"]


def test_upload_rejections(client, samples):
    r = post_file(client, "malformed.json", (samples / "malformed.json").read_bytes())
    assert r.status_code == 400 and r.json["error"] == "JSON malformé"
    r = post_file(client, "virus.exe", b"MZ")
    assert r.status_code == 400 and "non autorisée" in r.json["error"]
    r = client.post("/upload", data={}, content_type="multipart/form-data")
    assert r.status_code == 400


def test_upload_too_large_is_413(client):
    r = post_file(client, "big.csv", b"a" * (3 * 1024 * 1024))
    assert r.status_code == 413


def test_duplicate_flow(client, samples):
    content = (samples / "payments_180_18.json").read_bytes()
    first = post_file(client, "p.json", content).json["file"]
    client.post(f"/upload/{first['file_id']}/confirm", json={})
    second = post_file(client, "p.json", content).json["file"]
    assert second["duplicate_of"]["file_id"] == first["file_id"]
    r = client.post(f"/upload/{second['file_id']}/confirm", json={})
    assert r.status_code == 409 and r.json["duplicate_of"]["file_id"] == first["file_id"]
    assert client.post(f"/upload/{second['file_id']}/confirm", json={"force": True}).status_code == 202


def test_cancel_route(client, samples):
    f = post_file(client, "p.json", (samples / "payments_180_18.json").read_bytes()).json["file"]
    assert client.delete(f"/upload/{f['file_id']}").status_code == 204
    assert client.get(f"/upload/{f['file_id']}/status").status_code == 404


def test_upload_dir_check(tmp_path):
    from app import _check_upload_dir

    assert _check_upload_dir(str(tmp_path)) is True
    locked = tmp_path / "locked"
    locked.mkdir()
    locked.chmod(0o500)  # read-only, like the empty root-owned folder of a missing bind mount
    try:
        import os
        if os.geteuid() == 0:
            pytest.skip("root ignores permissions")
        assert "not writable" in _check_upload_dir(str(locked))
    finally:
        locked.chmod(0o700)
