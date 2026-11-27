"""SPA static serving: files, fallback to index.html, cache headers."""

import pytest
from conftest import FakePrincipals
from fastapi.testclient import TestClient

from health_assist.config import Settings
from health_assist.web import create_app


@pytest.fixture
def client(base_env, tmp_path):
    dist = tmp_path / "dist"
    (dist / "assets").mkdir(parents=True)
    (dist / "index.html").write_text("<html>synthetic app</html>")
    (dist / "assets" / "app-1a2b3c.js").write_text("console.log('synthetic')")
    (dist / "favicon.svg").write_text("<svg/>")
    (tmp_path / "outside.txt").write_text("must not be served")
    settings = Settings.from_env({**base_env, "HEALTH_STATIC_DIR": str(dist)})
    with TestClient(create_app(settings, principals=FakePrincipals())) as client:
        yield client


def test_hashed_assets_are_cached_long(client):
    response = client.get("/assets/app-1a2b3c.js")
    assert response.status_code == 200
    assert response.headers["cache-control"] == "public, max-age=31536000, immutable"
    assert response.headers["x-content-type-options"] == "nosniff"


def test_client_routes_fall_back_to_index_without_caching(client):
    for path in ("/", "/overview", "/clinical/labs/hba1c", "/index.html"):
        response = client.get(path)
        assert response.status_code == 200 and "synthetic app" in response.text, path
        assert response.headers["cache-control"] == "no-store"


def test_other_files_are_revalidated(client):
    assert client.get("/favicon.svg").headers["cache-control"] == "no-cache"


def test_missing_asset_and_api_paths_are_404(client):
    assert client.get("/assets/missing.js").status_code == 404
    assert client.get("/api/unknown", headers={}).status_code == 401  # identity is checked first
    assert client.get("/api/healthz").status_code == 200


def test_path_traversal_is_not_served(client):
    response = client.get("/..%2Foutside.txt")
    assert "must not be served" not in response.text


def test_non_get_on_static_paths_is_405(client):
    assert client.post("/overview").status_code == 405


def test_absent_static_directory_is_fine(base_env, tmp_path):
    settings = Settings.from_env({**base_env, "HEALTH_STATIC_DIR": str(tmp_path / "missing")})
    with TestClient(create_app(settings, principals=FakePrincipals())) as client:
        assert client.get("/overview").status_code == 404
        assert client.get("/api/healthz").status_code == 200
