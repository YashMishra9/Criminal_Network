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
