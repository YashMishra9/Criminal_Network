"""API-level tests for G3 (cases), §12.7 (evidence) and §12.10 (ingestion).

These exercise routing, response shapes and the DOC3 §13 error envelope with the
service layer stubbed; the real graph behaviour is covered by the Neo4j
integration tests.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.api import cases as cases_api
from app.api import evidence as evidence_api
from app.contracts.case import Case, CaseSummaryUnavailable, EdgeRef, Note
from app.contracts.errors import DatasetIsolationViolationError, NotFoundError
from app.main import app

client = TestClient(app)

CASE = Case(
    case_id="case-1",
    title="Operation Falcon",
    status="open",
    dataset="synthetic_demo",
    created_at="2024-03-01T00:00:00Z",
    updated_at="2024-03-01T00:00:00Z",
)

EDGE_REF = EdgeRef(
    edge_ref_id="er-1",
    relationship_id="rel-1",
    from_entity_id="a",
    to_entity_id="b",
    relationship_type="CALLED",
    created_at="2024-01-01T00:00:00Z",
)


class _FakeWorkspace:
    def __init__(self):
        self.calls = []
        self.error = None

    def _maybe_raise(self):
        if self.error is not None:
            raise self.error

    def create_case(self, title, dataset):
        self.calls.append(("create_case", title, dataset))
        self._maybe_raise()
        return CASE

    def case_detail(self, case_id):
        self.calls.append(("case_detail", case_id))
        self._maybe_raise()
        return {
            "case": CASE.model_dump(),
            "entities": [],
            "edge_refs": [],
            "evidence": [],
            "notes": [],
        }

    def add_entity(self, case_id, entity_id):
        self.calls.append(("add_entity", case_id, entity_id))
        self._maybe_raise()

    def add_relationship(self, case_id, relationship_id):
        self.calls.append(("add_relationship", case_id, relationship_id))
        self._maybe_raise()
        return EDGE_REF

    def add_note(self, case_id, text, about=None):
        self.calls.append(("add_note", case_id, text, about))
        self._maybe_raise()
        return Note(
            note_id="note-1",
            case_id=case_id,
            text=text,
            about_entity_id=(about or {}).get("id") if (about or {}).get("type") == "entity" else None,
            created_at="2024-03-02T00:00:00Z",
        )

    def generate_summary(self, case_id):
        self.calls.append(("generate_summary", case_id))
        self._maybe_raise()
        return CaseSummaryUnavailable(message="LLM unreachable")


@pytest.fixture()
def workspace(monkeypatch):
    fake = _FakeWorkspace()
    monkeypatch.setattr(cases_api, "case_workspace", fake)
    return fake


# ---------------------------------------------------------------------------
# §12.9 case endpoints
# ---------------------------------------------------------------------------

def test_create_case_returns_case(workspace):
    response = client.post("/api/v1/cases", json={"title": "Operation Falcon", "dataset": "synthetic_demo"})

    assert response.status_code == 200
    assert response.json()["case_id"] == "case-1"
    assert workspace.calls == [("create_case", "Operation Falcon", "synthetic_demo")]


def test_create_case_requires_title_and_dataset(workspace):
    response = client.post("/api/v1/cases", json={"title": "No dataset"})

    assert response.status_code == 400
    assert response.json()["error"]["type"] == "validation_error"
    assert workspace.calls == []


def test_get_case_returns_detail_shape(workspace):
    response = client.get("/api/v1/cases/case-1")

    assert response.status_code == 200
    body = response.json()
    assert set(body) == {"case", "entities", "edge_refs", "evidence", "notes"}
    assert body["case"]["case_id"] == "case-1"


def test_get_case_unknown_id_is_404_not_found(workspace):
    workspace.error = NotFoundError("Case 'nope' does not exist")

    response = client.get("/api/v1/cases/nope")

    assert response.status_code == 404
    assert response.json()["error"]["type"] == "not_found"


def test_add_entity_returns_204(workspace):
    response = client.post("/api/v1/cases/case-1/entities", json={"entity_id": "entity-1"})

    assert response.status_code == 204
    assert workspace.calls == [("add_entity", "case-1", "entity-1")]


def test_add_relationship_returns_existing_edge_ref(workspace):
    response = client.post("/api/v1/cases/case-1/relationships", json={"relationship_id": "rel-1"})

    assert response.status_code == 200
    assert response.json()["edge_ref_id"] == "er-1"
    assert response.json()["relationship_id"] == "rel-1"


def test_add_note_returns_note(workspace):
    response = client.post(
        "/api/v1/cases/case-1/notes",
        json={"text": "Key link", "about": {"type": "entity", "id": "entity-1"}},
    )

    assert response.status_code == 200
    assert response.json()["about_entity_id"] == "entity-1"


def test_dataset_isolation_violation_uses_the_error_envelope(workspace):
    workspace.error = DatasetIsolationViolationError("Entity 'x' is from live_public")

    response = client.post("/api/v1/cases/case-1/entities", json={"entity_id": "x"})

    assert response.status_code == 400
    body = response.json()
    assert body["error"]["type"] == "dataset_isolation_violation"
    assert "live_public" in body["error"]["message"]


def test_summary_passes_through_llm_unavailable(workspace):
    response = client.get("/api/v1/cases/case-1/summary")

    assert response.status_code == 200
    assert response.json() == {"status": "llm_unavailable", "message": "LLM unreachable"}


# ---------------------------------------------------------------------------
# §12.7 evidence endpoint — selector validation
# ---------------------------------------------------------------------------

def test_evidence_requires_exactly_one_selector():
    assert client.get("/api/v1/evidence").status_code == 400

    response = client.get("/api/v1/evidence?entity_id=a&finding_id=b")
    assert response.status_code == 400
    assert response.json()["error"]["type"] == "validation_error"


def test_evidence_returns_resolver_output(monkeypatch):
    from app.contracts.evidence import Evidence

    class _FakeResolver:
        def for_entity(self, entity_id):
            return [
                Evidence(
                    evidence_id="ev-1",
                    dataset="synthetic_demo",
                    source_id="fir_001",
                    source_type="FIR",
                    ingested_at="2024-01-20T00:00:00Z",
                )
            ]

    monkeypatch.setattr(evidence_api, "evidence_resolver", _FakeResolver())
    monkeypatch.setattr(evidence_api, "_exists", lambda cypher, value: True)

    response = client.get("/api/v1/evidence?entity_id=entity-1")

    assert response.status_code == 200
    assert [item["evidence_id"] for item in response.json()["evidence"]] == ["ev-1"]


def test_evidence_unknown_id_is_404(monkeypatch):
    monkeypatch.setattr(evidence_api, "_exists", lambda cypher, value: False)

    response = client.get("/api/v1/evidence?entity_id=missing")

    assert response.status_code == 404
    assert response.json()["error"]["type"] == "not_found"


# ---------------------------------------------------------------------------
# §12.10 ingestion status
# ---------------------------------------------------------------------------

def test_ingestion_status_reports_configured_adapters():
    response = client.get("/api/v1/ingestion/status")

    assert response.status_code == 200
    adapters = response.json()["adapters"]
    by_id = {adapter["adapter_id"]: adapter for adapter in adapters}
    assert "synthetic_v1" in by_id
    assert by_id["synthetic_v1"]["dataset"] == "synthetic_demo"
    assert by_id["synthetic_v1"]["enabled"] is True
    # Contract Invariant 7: the live adapter is off by default.
    assert by_id["rss_public_v1"]["enabled"] is False


def test_ingestion_run_rejects_unknown_adapter():
    response = client.post("/api/v1/ingestion/run?adapter_id=nope")

    assert response.status_code == 400
    assert response.json()["error"]["type"] == "validation_error"


def test_ingestion_run_reports_disabled_live_adapter():
    response = client.post("/api/v1/ingestion/run?adapter_id=rss_public_v1")

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "error"
    assert body["records_ingested"] == 0
    assert "LIVE_ADAPTER_ENABLED" in body["message"]
