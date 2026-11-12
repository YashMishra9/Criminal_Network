from unittest.mock import MagicMock

import pytest
from neo4j.exceptions import ServiceUnavailable

from app.cases.workspace import CaseWorkspace
from app.contracts.case import Case, EdgeRef, Note
from app.contracts.errors import (
    DatasetIsolationViolationError,
    GraphUnavailableError,
    NotFoundError,
    ValidationError,
)


class _Result:
    def __init__(self, records=()):
        self.records = list(records)

    def single(self):
        return self.records[0] if self.records else None

    def __iter__(self):
        return iter(self.records)


def _workspace(monkeypatch, *results):
    tx = MagicMock()
    tx.run.side_effect = [
        _Result([result]) if isinstance(result, dict) else _Result(result)
        for result in results
    ]
    session = MagicMock()
    session.execute_write.side_effect = lambda callback: callback(tx)
    session_context = MagicMock()
    session_context.__enter__.return_value = session
    session_context.__exit__.return_value = False
    monkeypatch.setattr("app.cases.workspace.get_session", lambda: session_context)
    return CaseWorkspace(), tx


def _edge_ref_record():
    return {
        "edge_ref_id": "edge-1",
        "relationship_id": "rel-1",
        "from_entity_id": "entity-1",
        "to_entity_id": "entity-2",
        "relationship_type": "CALLED",
        "created_at": "2024-01-01T00:00:00Z",
        "dataset": "synthetic_demo",
    }


def test_create_case_persists_case_and_returns_contract(monkeypatch):
    workspace, tx = _workspace(
        monkeypatch,
        {
            "case_id": "case-1",
            "title": "Investigation",
            "status": "open",
            "dataset": "synthetic_demo",
            "created_at": "2024-01-01T00:00:00Z",
            "updated_at": "2024-01-01T00:00:00Z",
        },
    )

    case = workspace.create_case("Investigation", "synthetic_demo")

    assert isinstance(case, Case)
    assert case.status == "open"
    assert case.dataset == "synthetic_demo"
    assert tx.run.call_count == 1
    assert "CREATE (c:Case" in tx.run.call_args.args[0]
    assert tx.run.call_args.args[1]["dataset"] == "synthetic_demo"


def test_create_case_rejects_unsupported_dataset_before_graph_write(monkeypatch):
    workspace = CaseWorkspace()
    get_session = MagicMock()
    monkeypatch.setattr("app.cases.workspace.get_session", get_session)

    with pytest.raises(ValidationError, match="Unsupported dataset"):
        workspace.create_case("Investigation", "all")

    get_session.assert_not_called()


def test_add_and_remove_entity_are_dataset_scoped_and_idempotent(monkeypatch):
    workspace, tx = _workspace(
        monkeypatch,
        {"dataset": "synthetic_demo"},
        {"dataset": "synthetic_demo"},
        {"entity_id": "entity-1"},
        {"dataset": "synthetic_demo"},
        {"dataset": "synthetic_demo"},
        [],
    )

    workspace.add_entity("case-1", "entity-1")
    workspace.remove_entity("case-1", "entity-1")

    add_query, add_params = tx.run.call_args_list[2].args
    remove_query, _ = tx.run.call_args_list[5].args
    assert "MERGE (c)-[:INCLUDES_ENTITY]->(n)" in add_query
    assert add_params["dataset"] == "synthetic_demo"
    assert "DELETE association" in remove_query
    assert "DELETE n" not in remove_query


def test_add_relationship_reuses_existing_edgeref_without_creating_one(monkeypatch):
    edge_ref_row = _edge_ref_record()
    workspace, tx = _workspace(
        monkeypatch,
        {"dataset": "synthetic_demo"},
        [{"dataset": "synthetic_demo"}],
        [edge_ref_row],
        {
            "edge_ref_id": "edge-1",
            "relationship_id": "rel-1",
            "from_entity_id": "entity-1",
            "to_entity_id": "entity-2",
            "relationship_type": "CALLED",
            "created_at": "2024-01-01T00:00:00Z",
        },
    )

    edge_ref = workspace.add_relationship("case-1", "rel-1")

    assert isinstance(edge_ref, EdgeRef)
    assert edge_ref.edge_ref_id == "edge-1"
    assert edge_ref.relationship_id == "rel-1"
    lookup_query = tx.run.call_args_list[2].args[0]
    association_query = tx.run.call_args_list[3].args[0]
    assert "(er:EdgeRef {relationship_id: $relationship_id})" in lookup_query
    assert "MERGE (c)-[:INCLUDES_EDGE]->(er)" in association_query
    assert "CREATE (er:EdgeRef" not in association_query
    assert "MERGE (er:EdgeRef" not in association_query


def test_add_relationship_fails_if_existing_edgeref_is_missing(monkeypatch):
    workspace, tx = _workspace(
        monkeypatch,
        {"dataset": "synthetic_demo"},
        [{"dataset": "synthetic_demo"}],
        [],
    )

    with pytest.raises(RuntimeError, match="has no EdgeRef"):
        workspace.add_relationship("case-1", "rel-1")

    assert tx.run.call_count == 3


def test_add_relationship_fails_if_multiple_edgerefs_exist(monkeypatch):
    workspace, tx = _workspace(
        monkeypatch,
        {"dataset": "synthetic_demo"},
        [{"dataset": "synthetic_demo"}],
        [_edge_ref_record(), {**_edge_ref_record(), "edge_ref_id": "edge-duplicate"}],
    )

    with pytest.raises(RuntimeError, match="multiple EdgeRefs"):
        workspace.add_relationship("case-1", "rel-1")

    assert tx.run.call_count == 3


def test_remove_relationship_removes_only_case_association(monkeypatch):
    workspace, tx = _workspace(
        monkeypatch,
        {"dataset": "synthetic_demo"},
        [{"relationship_id": "rel-1", "dataset": "synthetic_demo"}],
        [{"dataset": "synthetic_demo"}],
        [],
    )

    workspace.remove_relationship("case-1", "edge-1")

    query = tx.run.call_args.args[0]
    assert "DELETE association" in query
    assert "DELETE er" not in query


def test_add_evidence_associates_existing_same_dataset_evidence(monkeypatch):
    workspace, tx = _workspace(
        monkeypatch,
        {"dataset": "synthetic_demo"},
        {"dataset": "synthetic_demo"},
        {"evidence_id": "evidence-1"},
    )

    workspace.add_evidence("case-1", "evidence-1")

    query, params = tx.run.call_args.args
    assert "MERGE (c)-[:INCLUDES_EVIDENCE]->(ev)" in query
    assert params["dataset"] == "synthetic_demo"


def test_add_note_without_about_persists_case_scoped_note(monkeypatch):
    workspace, tx = _workspace(
        monkeypatch,
        {"dataset": "synthetic_demo"},
        {
            "note_id": "note-1",
            "case_id": "case-1",
            "text": "Review this source.",
            "created_at": "2024-01-01T00:00:00Z",
        },
    )

    note = workspace.add_note("case-1", "Review this source.")

    assert isinstance(note, Note)
    assert note.case_id == "case-1"
    assert note.text == "Review this source."
    assert note.about_entity_id is None
    query = tx.run.call_args.args[0]
    assert "CREATE (n:Note" in query
    assert "dataset:" not in query


@pytest.mark.parametrize(
    ("about", "target_records", "expected_about_field"),
    [
        (
            {"type": "entity", "id": "entity-1"},
            [{"dataset": "synthetic_demo"}],
            "about_entity_id",
        ),
        (
            {"type": "evidence", "id": "evidence-1"},
            [{"dataset": "synthetic_demo"}],
            "about_evidence_id",
        ),
        (
            {"type": "edge_ref", "id": "edge-1"},
            [
                [{"relationship_id": "rel-1", "dataset": "synthetic_demo"}],
                [{"dataset": "synthetic_demo"}],
            ],
            "about_edge_ref_id",
        ),
    ],
)
def test_add_note_about_target_checks_dataset_and_returns_target_reference(
    monkeypatch, about, target_records, expected_about_field
):
    records = [{"dataset": "synthetic_demo"}]
    records.extend(target_records)
    records.append(
        {
            "note_id": "note-1",
            "case_id": "case-1",
            "text": "Note",
            "created_at": "2024-01-01T00:00:00Z",
            expected_about_field: about["id"],
        }
    )
    workspace, tx = _workspace(monkeypatch, *records)

    note = workspace.add_note("case-1", "Note", about)

    assert getattr(note, expected_about_field) == about["id"]
    query = tx.run.call_args.args[0]
    assert "CREATE (n)-[:ABOUT]->(target)" in query
    assert "target.dataset = $dataset" in query


@pytest.mark.parametrize(
    ("method", "preflight_results"),
    [
        ("add_entity", [{"dataset": "synthetic_demo"}, {"dataset": "live_public"}]),
        ("remove_entity", [{"dataset": "synthetic_demo"}, {"dataset": "live_public"}]),
        ("add_relationship", [{"dataset": "synthetic_demo"}, [{"dataset": "live_public"}]]),
        (
            "add_evidence",
            [{"dataset": "synthetic_demo"}, {"dataset": "live_public"}],
        ),
        (
            "add_note",
            [{"dataset": "synthetic_demo"}, {"dataset": "live_public"}],
        ),
    ],
)
def test_cross_dataset_associations_are_rejected_before_write(
    monkeypatch, method, preflight_results
):
    workspace, tx = _workspace(monkeypatch, *preflight_results)

    with pytest.raises(DatasetIsolationViolationError):
        if method == "add_note":
            workspace.add_note("case-1", "Note", {"type": "entity", "id": "entity-1"})
        else:
            item_id = (
                "entity-1"
                if "entity" in method
                else "rel-1"
                if "relationship" in method
                else "evidence-1"
            )
            getattr(workspace, method)("case-1", item_id)

    assert tx.run.call_count == len(preflight_results)


def test_remove_relationship_rejects_cross_dataset_relationship(monkeypatch):
    workspace, tx = _workspace(
        monkeypatch,
        {"dataset": "synthetic_demo"},
        [{"relationship_id": "rel-1", "dataset": "live_public"}],
        [{"dataset": "live_public"}],
    )

    with pytest.raises(DatasetIsolationViolationError):
        workspace.remove_relationship("case-1", "edge-1")

    assert tx.run.call_count == 3


@pytest.mark.parametrize(
    ("about", "target_results"),
    [
        (
            {"type": "evidence", "id": "evidence-1"},
            [{"dataset": "live_public"}],
        ),
        (
            {"type": "edge_ref", "id": "edge-1"},
            [
                [{"relationship_id": "rel-1", "dataset": "live_public"}],
                [{"dataset": "live_public"}],
            ],
        ),
    ],
)
def test_add_note_rejects_cross_dataset_about_target(monkeypatch, about, target_results):
    results = [{"dataset": "synthetic_demo"}, *target_results]
    workspace, tx = _workspace(monkeypatch, *results)

    with pytest.raises(DatasetIsolationViolationError):
        workspace.add_note("case-1", "Note", about)

    assert tx.run.call_count == len(results)


def test_add_entity_reports_missing_entity_without_writing(monkeypatch):
    workspace, tx = _workspace(
        monkeypatch,
        {"dataset": "synthetic_demo"},
        [],
    )

    with pytest.raises(NotFoundError, match="Entity 'missing' not found"):
        workspace.add_entity("case-1", "missing")

    assert tx.run.call_count == 2


def test_association_reports_missing_case_without_writing(monkeypatch):
    workspace, tx = _workspace(monkeypatch, [])

    with pytest.raises(NotFoundError, match="Case 'missing' not found"):
        workspace.add_evidence("missing", "evidence-1")

    assert tx.run.call_count == 1


@pytest.mark.parametrize(
    "about",
    [
        {"type": "unsupported", "id": "item-1"},
        {"type": "entity"},
        {"type": "evidence", "id": []},
    ],
)
def test_add_note_rejects_invalid_about_shape_before_graph_access(monkeypatch, about):
    workspace = CaseWorkspace()
    get_session = MagicMock()
    monkeypatch.setattr("app.cases.workspace.get_session", get_session)

    with pytest.raises(ValidationError, match="about must contain"):
        workspace.add_note("case-1", "Note", about)

    get_session.assert_not_called()


def test_graph_unavailability_is_reported_as_contract_error(monkeypatch):
    workspace = CaseWorkspace()
    session = MagicMock()
    session.execute_write.side_effect = ServiceUnavailable("offline")
    session_context = MagicMock()
    session_context.__enter__.return_value = session
    session_context.__exit__.return_value = False
    monkeypatch.setattr("app.cases.workspace.get_session", lambda: session_context)

    with pytest.raises(GraphUnavailableError):
        workspace.create_case("Investigation", "synthetic_demo")
