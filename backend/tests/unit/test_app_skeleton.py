"""Unit tests for Task A1: FastAPI App Skeleton.

Tests:
1. App starts and all 8 router groups are mounted with /api/v1 prefix.
2. No documented DOC3 §12 route is still a 501 stub — every endpoint group has been
   implemented by its owning track (C6, D5, C4/C6 evidence, F4 ask, G3 cases,
   §12.10 ingestion), so this file now guards against a route silently disappearing
   or regressing to a stub.
"""

import pytest
from fastapi.testclient import TestClient

from app.main import app

client = TestClient(app)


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


DOCUMENTED_ROUTES = [
    ("GET", "/api/v1/entities/search"),
    ("GET", "/api/v1/entities/entity_123"),
    ("GET", "/api/v1/entities/entity_123/relationships"),
    ("GET", "/api/v1/graph"),
    ("GET", "/api/v1/analytics"),
    ("GET", "/api/v1/analytics/shortest-path"),
    ("GET", "/api/v1/patterns"),
    ("GET", "/api/v1/evidence"),
    ("POST", "/api/v1/ask"),
    ("POST", "/api/v1/cases"),
    ("GET", "/api/v1/cases/case_123"),
    ("POST", "/api/v1/cases/case_123/entities"),
    ("POST", "/api/v1/cases/case_123/relationships"),
    ("POST", "/api/v1/cases/case_123/notes"),
    ("GET", "/api/v1/cases/case_123/summary"),
    ("POST", "/api/v1/ingestion/run"),
    ("GET", "/api/v1/ingestion/status"),
]


@pytest.mark.parametrize("method,path", DOCUMENTED_ROUTES)
def test_documented_routes_are_implemented(method: str, path: str):
    """Every DOC3 §12 route exists and no longer answers with a 501 stub.

    Without Neo4j these routes answer with a typed DOC3 §13 error envelope or a
    validation error — never the A1 placeholder 501.
    """
    if method == "GET":
        response = client.get(path)
    elif method == "POST":
        response = client.post(path, json={})
    else:
        pytest.fail(f"Unsupported method: {method}")

    assert response.status_code != 501, (
        f"{method} {path} is still an unimplemented stub: {response.text}"
    )
    assert response.status_code in (200, 204, 400, 404, 503), (
        f"Unexpected status for {method} {path}: {response.status_code} {response.text}"
    )
