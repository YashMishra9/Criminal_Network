"""Unit tests for Task A1: FastAPI App Skeleton and route registration."""

import pytest
from fastapi.testclient import TestClient

from app.main import app

client = TestClient(app, raise_server_exceptions=False)


def test_routers_mounted():
    """Verify all 8 DOC3 §12 router groups are mounted under /api/v1."""
    registered_paths = list(app.openapi()["paths"].keys())

    expected_prefixes = [
        "/api/v1/entities",
        "/api/v1/graph",
        "/api/v1/analytics",
        "/api/v1/patterns",
        "/api/v1/evidence",
        "/api/v1/ask",
        "/api/v1/cases",
        "/api/v1/ingestion",
    ]

    for prefix in expected_prefixes:
        matches = [p for p in registered_paths if p.startswith(prefix)]
        assert len(matches) > 0, f"Router prefix {prefix} is not mounted in app routes"


@pytest.mark.parametrize(
    "method,path",
    [
        ("GET", "/api/v1/evidence"),
        ("POST", "/api/v1/ask"),
        ("POST", "/api/v1/ingestion/run"),
        ("GET", "/api/v1/ingestion/status"),
    ],
)
def test_routes_are_implemented_not_missing_or_stubbed(method: str, path: str):
    if method == "GET":
        response = client.get(path)
    else:
        response = client.post(path, json={})

    assert response.status_code not in (404, 501), response.text


def test_cors_allows_frontend_origin():
    """Verify CORS headers are returned for local Next.js and Vercel origins."""
    response = client.options(
        "/api/v1/graph",
        headers={
            "Origin": "http://localhost:3000",
            "Access-Control-Request-Method": "GET",
        },
    )
    assert response.status_code == 200
    assert response.headers.get("access-control-allow-origin") == "http://localhost:3000"

    vercel_resp = client.options(
        "/api/v1/ask",
        headers={
            "Origin": "https://criminal-network-demo.vercel.app",
            "Access-Control-Request-Method": "POST",
        },
    )
    assert vercel_resp.status_code == 200
    assert (
        vercel_resp.headers.get("access-control-allow-origin")
        == "https://criminal-network-demo.vercel.app"
    )


def test_health_endpoint_returns_200_when_neo4j_connected(monkeypatch):
    """GET /api/v1/health succeeds when Neo4j connectivity check passes."""
    from app import main as app_main

    monkeypatch.setattr(app_main, "health_check", lambda: True)
    response = client.get("/api/v1/health")
    assert response.status_code == 200
    payload = response.json()
    assert payload["status"] == "ok"
    assert payload["neo4j"] == "connected"
    assert payload["live_adapter_enabled"] is False


def test_health_endpoint_returns_503_when_neo4j_unavailable(monkeypatch):
    """GET /api/v1/health returns DOC3 §13 graph_unavailable when Neo4j is down."""
    from app import main as app_main

    monkeypatch.setattr(app_main, "health_check", lambda: False)
    response = client.get("/api/v1/health")
    assert response.status_code == 503
    assert response.json()["error"]["type"] == "graph_unavailable"
