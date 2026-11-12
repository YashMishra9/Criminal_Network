from contextlib import contextmanager
from unittest.mock import MagicMock

from fastapi.testclient import TestClient
from neo4j.exceptions import ServiceUnavailable

from app.api import cases as cases_api
from app.contracts.case import Case, EdgeRef, Note
from app.contracts.errors import DatasetIsolationViolationError
from app.contracts.evidence import Evidence
from app.main import app
from app.cases.workspace import CaseSummaryOk

client = TestClient(app)


class _Result:
    def __init__(self, record=None, records=()):
        self.record = record
        self.records = list(records)

    def single(self):
        return self.record

    def data(self):
        return self.records


def _case():
    return Case(
        case_id="case-1",
        title="Operation Apex",
        status="open",
        dataset="synthetic_demo",
        created_at="2024-01-01T00:00:00Z",
        updated_at="2024-01-01T00:00:00Z",
    )


def _entity_record(dataset="synthetic_demo"):
    return {
        "case_dataset": "synthetic_demo",
        "item_dataset": dataset,
        "entity_type": "Person",
        "entity_id": "entity-1",
        "display_name": "Asha",
        "attributes_json": "{}",
        "resolved_from": ["mention-1"],
        "resolution_method": "exact_match",
        "created_at": "2024-01-01T00:00:00Z",
        "updated_at": "2024-01-01T00:00:00Z",
    }


def _edge_record():
    return {
        "case_dataset": "synthetic_demo",
        "edge_ref_dataset": "synthetic_demo",
        "edge_ref_id": "edge-1",
        "edge_relationship_id": "rel-1",
        "from_entity_id": "entity-1",
        "to_entity_id": "entity-2",
        "relationship_type": "CALLED",
        "created_at": "2024-01-01T00:00:00Z",
        "relationship_id": "rel-1",
        "relationship_dataset": "synthetic_demo",
    }


def _note_record():
    return {
        "case_dataset": "synthetic_demo",
        "note_id": "note-1",
        "case_id": "case-1",
        "text": "Check the source record.",
        "created_at": "2024-01-02T00:00:00Z",
        "target_dataset": "synthetic_demo",
        "about_entity_id": "entity-1",
        "about_edge_ref_id": None,
        "about_evidence_id": None,
    }


def _patch_case_graph(
    monkeypatch,
    *,
    case_record=None,
    entity_records=(),
    edge_records=(),
    note_records=(),
):
    results = [
        _Result(record=case_record),
        _Result(records=entity_records),
        _Result(records=edge_records),
        _Result(records=note_records),
    ]
    session = MagicMock()
    session.run.side_effect = results

    @contextmanager
    def get_session():
        yield session

    monkeypatch.setattr(cases_api, "get_session", get_session)
    return session


def _evidence():
    return Evidence(
        evidence_id="evidence-1",
        dataset="synthetic_demo",
        source_id="source-1",
        source_type="FIR",
        ingested_at="2024-01-01T00:00:00Z",
    )


def test_case_api_full_building_and_read_flow(monkeypatch):
    workspace = MagicMock()
    workspace.create_case.return_value = _case()
    workspace.add_relationship.return_value = EdgeRef(
        edge_ref_id="edge-1",
        relationship_id="rel-1",
        from_entity_id="entity-1",
        to_entity_id="entity-2",
        relationship_type="CALLED",
        created_at="2024-01-01T00:00:00Z",
    )
    workspace.add_note.return_value = Note(
        note_id="note-1",
        case_id="case-1",
        text="Check the source record.",
        about_entity_id="entity-1",
        created_at="2024-01-02T00:00:00Z",
    )
    workspace.generate_summary.return_value = CaseSummaryOk(
        summary="The case materials show a documented connection.",
        generated_at="2024-01-03T00:00:00Z",
    )
    monkeypatch.setattr(cases_api, "case_workspace", workspace)
    session = _patch_case_graph(
        monkeypatch,
        case_record=_case().model_dump(),
        entity_records=[_entity_record()],
        edge_records=[_edge_record()],
        note_records=[_note_record()],
    )
    evidence_resolver = MagicMock()
    evidence_resolver.for_case.return_value = [_evidence()]
    monkeypatch.setattr(cases_api, "evidence_resolver", evidence_resolver)

    created = client.post(
        "/api/v1/cases",
        json={"title": "Operation Apex", "dataset": "synthetic_demo"},
    )
    added_entity = client.post(
        "/api/v1/cases/case-1/entities", json={"entity_id": "entity-1"}
    )
    added_relationship = client.post(
        "/api/v1/cases/case-1/relationships",
        json={"relationship_id": "rel-1"},
    )
    added_note = client.post(
        "/api/v1/cases/case-1/notes",
        json={
            "text": "Check the source record.",
            "about": {"type": "entity", "id": "entity-1"},
        },
    )
    details = client.get("/api/v1/cases/case-1")
    summary = client.get("/api/v1/cases/case-1/summary")

    assert created.status_code == 200
    assert created.json()["case_id"] == "case-1"
    assert added_entity.status_code == 204
    assert added_entity.content == b""
    assert added_relationship.json()["edge_ref_id"] == "edge-1"
    assert added_note.json()["about_entity_id"] == "entity-1"
    assert details.status_code == 200
    assert set(details.json()) == {"case", "entities", "edge_refs", "evidence", "notes"}
    assert details.json()["entities"][0]["entity_id"] == "entity-1"
    assert details.json()["edge_refs"][0]["relationship_id"] == "rel-1"
    assert details.json()["evidence"][0]["evidence_id"] == "evidence-1"
    assert details.json()["notes"][0]["note_id"] == "note-1"
    assert summary.json()["status"] == "ok"

    workspace.create_case.assert_called_once_with("Operation Apex", "synthetic_demo")
    workspace.add_entity.assert_called_once_with("case-1", "entity-1")
    workspace.add_relationship.assert_called_once_with("case-1", "rel-1")
    workspace.add_note.assert_called_once_with(
        "case-1",
        "Check the source record.",
        {"type": "entity", "id": "entity-1"},
    )
    workspace.generate_summary.assert_called_once_with("case-1")
    evidence_resolver.for_case.assert_called_once_with("case-1")
    assert all(
        "Evidence" not in call.args[0] for call in session.run.call_args_list
    )


def test_case_details_returns_empty_collections_for_empty_case(monkeypatch):
    _patch_case_graph(
        monkeypatch,
        case_record=_case().model_dump(),
    )
    evidence_resolver = MagicMock()
    evidence_resolver.for_case.return_value = []
    monkeypatch.setattr(cases_api, "evidence_resolver", evidence_resolver)

    response = client.get("/api/v1/cases/case-1")

    assert response.status_code == 200
    assert response.json()["entities"] == []
    assert response.json()["edge_refs"] == []
    assert response.json()["evidence"] == []
    assert response.json()["notes"] == []


def test_case_api_surfaces_g1_dataset_isolation_error_envelope(monkeypatch):
    workspace = MagicMock()
    workspace.add_entity.side_effect = DatasetIsolationViolationError(
        "Cannot associate entity from another dataset.",
        details={"case_id": "case-1", "entity_id": "entity-1"},
    )
    monkeypatch.setattr(cases_api, "case_workspace", workspace)

    response = client.post(
        "/api/v1/cases/case-1/entities", json={"entity_id": "entity-1"}
    )

    assert response.status_code == 400
    assert response.json()["error"]["type"] == "dataset_isolation_violation"


def test_case_details_rejects_cross_dataset_entity(monkeypatch):
    _patch_case_graph(
        monkeypatch,
        case_record=_case().model_dump(),
        entity_records=[_entity_record(dataset="live_public")],
    )
    evidence_resolver = MagicMock()
    monkeypatch.setattr(cases_api, "evidence_resolver", evidence_resolver)

    response = client.get("/api/v1/cases/case-1")

    assert response.status_code == 400
    assert response.json()["error"]["type"] == "dataset_isolation_violation"
    evidence_resolver.for_case.assert_not_called()


def test_case_details_reports_missing_case(monkeypatch):
    _patch_case_graph(monkeypatch, case_record=None)

    response = client.get("/api/v1/cases/missing")

    assert response.status_code == 404
    assert response.json()["error"]["type"] == "not_found"


def test_case_details_maps_resolver_failure_to_graph_unavailable(monkeypatch):
    _patch_case_graph(case_record=_case().model_dump(), monkeypatch=monkeypatch)

    def resolver_failure(case_id):
        raise ServiceUnavailable("resolver unavailable")

    monkeypatch.setattr(cases_api.evidence_resolver, "for_case", resolver_failure)

    response = client.get("/api/v1/cases/case-1")

    assert response.status_code == 503
    assert response.json()["error"]["type"] == "graph_unavailable"
