from __future__ import annotations

from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from neo4j.exceptions import ServiceUnavailable

from app.contracts.errors import DatasetIsolationViolationError
from app.contracts.evidence import Evidence
from app.main import app

client = TestClient(app, raise_server_exceptions=False)


def _evidence(dataset: str = "synthetic_demo") -> Evidence:
    return Evidence(
        evidence_id="ev-1",
        dataset=dataset,
        source_id="record-1",
        source_type="FIR",
        ingested_at="2025-01-01T00:00:00Z",
        snippet="source excerpt",
    )


def test_get_evidence_uses_resolver_and_returns_contract_shape():
    with patch(
        "app.api.evidence.evidence_resolver.for_relationship",
        return_value=[_evidence()],
    ) as resolver:
        response = client.get(
            "/api/v1/evidence",
            params={"relationship_id": "rel-1"},
        )

    assert response.status_code == 200
    assert response.json() == {"evidence": [_evidence().model_dump()]}
    resolver.assert_called_once_with("rel-1")


def test_get_evidence_returns_empty_list_when_reference_has_no_evidence():
    with patch(
        "app.api.evidence.evidence_resolver.for_entity",
        return_value=[],
    ) as resolver:
        response = client.get(
            "/api/v1/evidence",
            params={"entity_id": "entity-without-evidence"},
        )

    assert response.status_code == 200
    assert response.json() == {"evidence": []}
    resolver.assert_called_once_with("entity-without-evidence")


@pytest.mark.parametrize(
    "params",
    [
        {},
        {"entity_id": "entity-1", "finding_id": "finding-1"},
        {"decision_id": "   "},
        {"case_id": "case-1"},
    ],
)
def test_get_evidence_rejects_missing_ambiguous_or_empty_reference(params):
    response = client.get("/api/v1/evidence", params=params)

    assert response.status_code == 400
    assert response.json()["error"]["type"] == "validation_error"


def test_get_evidence_does_not_combine_multiple_dataset_references():
    with patch("app.api.evidence.evidence_resolver.for_entity") as entity_resolver:
        response = client.get(
            "/api/v1/evidence",
            params={
                "entity_id": "synthetic-entity",
                "finding_id": "live-finding",
            },
        )

    assert response.status_code == 400
    assert response.json()["error"]["type"] == "validation_error"
    entity_resolver.assert_not_called()


def test_get_evidence_preserves_dataset_isolation_error():
    error = DatasetIsolationViolationError(
        "Evidence is linked across datasets.",
        details={"case_dataset": "synthetic_demo", "item_dataset": "live_public"},
    )
    with patch(
        "app.api.evidence.evidence_resolver.for_entity",
        side_effect=error,
    ):
        response = client.get(
            "/api/v1/evidence",
            params={"entity_id": "entity-1"},
        )

    assert response.status_code == 400
    assert response.json()["error"]["type"] == "dataset_isolation_violation"


def test_get_evidence_maps_neo4j_failure_to_graph_unavailable():
    with patch(
        "app.api.evidence.evidence_resolver.for_finding",
        side_effect=ServiceUnavailable("database down"),
    ):
        response = client.get(
            "/api/v1/evidence",
            params={"finding_id": "finding-1"},
        )

    assert response.status_code == 503
    assert response.json()["error"]["type"] == "graph_unavailable"


def test_get_evidence_maps_unexpected_resolver_failure_to_internal_error():
    with patch(
        "app.api.evidence.evidence_resolver.for_resolution_decision",
        side_effect=RuntimeError("resolver failed"),
    ):
        response = client.get(
            "/api/v1/evidence",
            params={"decision_id": "decision-1"},
        )

    assert response.status_code == 500
    assert response.json()["error"]["type"] == "internal_error"
