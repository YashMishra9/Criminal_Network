"""Unit tests for G1/G2 — Case Workspace (DOC3 §11, §6.5, Invariants 11/12/16).

The graph is a recording fake so these tests can assert what Case Workspace does
and does not write; the real traversal is covered by the Neo4j integration test
in `tests/integration/test_case_workspace_neo4j.py`.
"""

from __future__ import annotations

from contextlib import contextmanager

import pytest

from app.cases import workspace as workspace_module
from app.cases.workspace import CaseWorkspace
from app.contracts.case import CaseSummaryOk, CaseSummaryUnavailable
from app.contracts.errors import (
    DatasetIsolationViolationError,
    NotFoundError,
    ValidationError,
)
from app.llm.client import LLMResultOk, LLMResultUnavailable


# ---------------------------------------------------------------------------
# Recording fake Neo4j session
# ---------------------------------------------------------------------------

class _Row(dict):
    def data(self):
        return dict(self)


class _Result:
    def __init__(self, rows):
        self._rows = list(rows)

    def single(self):
        return self._rows[0] if self._rows else None

    def __iter__(self):
        return iter(self._rows)


class _FakeSession:
    def __init__(self, routes, queries):
        self._routes = routes
        self.queries = queries

    def run(self, cypher, params=None):
        self.queries.append((cypher, params or {}))
        for needle, rows in self._routes:
            if needle in cypher:
                return _Result(rows)
        return _Result([])


def _patch_graph(monkeypatch, routes):
    queries = []

    @contextmanager
    def fake_get_session():
        yield _FakeSession(routes, queries)

    monkeypatch.setattr(workspace_module, "get_session", fake_get_session)
    return queries


CASE_ROW = {
    "case_id": "case-1",
    "title": "Operation Falcon",
    "status": "open",
    "dataset": "synthetic_demo",
    "created_at": "2024-03-01T00:00:00Z",
    "updated_at": "2024-03-01T00:00:00Z",
}


def _case_routes(extra=()):
    # Specific routes first: the generic case lookup substring also appears inside
    # the association queries that start with the same MATCH clause.
    routes = list(extra)
    routes.append(("MATCH (c:Case {case_id: $case_id})", [_Row(CASE_ROW)]))
    return routes


# ---------------------------------------------------------------------------
# create_case
# ---------------------------------------------------------------------------

def test_create_case_writes_an_open_case_node(monkeypatch):
    queries = _patch_graph(monkeypatch, [])

    case = CaseWorkspace().create_case("Operation Falcon", "synthetic_demo")

    assert case.status == "open"
    assert case.dataset == "synthetic_demo"
    assert case.title == "Operation Falcon"
    create_queries = [q for q, _ in queries if "CREATE (c:Case" in q]
    assert len(create_queries) == 1


def test_create_case_rejects_unknown_dataset_and_blank_title(monkeypatch):
    _patch_graph(monkeypatch, [])
    service = CaseWorkspace()

    with pytest.raises(ValidationError):
        service.create_case("Title", "combined")
    with pytest.raises(ValidationError):
        service.create_case("   ", "synthetic_demo")


# ---------------------------------------------------------------------------
# Invariant 11 — dataset isolation
# ---------------------------------------------------------------------------

def test_add_entity_from_another_dataset_is_rejected(monkeypatch):
    routes = _case_routes([("WHERE n.entity_id = $entity_id", [_Row({"dataset": "live_public"})])])
    queries = _patch_graph(monkeypatch, routes)

    with pytest.raises(DatasetIsolationViolationError) as excinfo:
        CaseWorkspace().add_entity("case-1", "entity-1")

    assert excinfo.value.error_type == "dataset_isolation_violation"
    assert not [q for q, _ in queries if "INCLUDES_ENTITY" in q], (
        "no association may be written when the dataset check fails"
    )


def test_add_evidence_from_another_dataset_is_rejected(monkeypatch):
    routes = _case_routes(
        [("MATCH (ev:Evidence {evidence_id: $evidence_id})", [_Row({"dataset": "live_public"})])]
    )
    queries = _patch_graph(monkeypatch, routes)

    with pytest.raises(DatasetIsolationViolationError):
        CaseWorkspace().add_evidence("case-1", "ev-1")

    assert not [q for q, _ in queries if "INCLUDES_EVIDENCE" in q]


def test_add_relationship_from_another_dataset_is_rejected(monkeypatch):
    routes = _case_routes(
        [
            (
                "MATCH (er:EdgeRef {relationship_id: $relationship_id})",
                [
                    _Row(
                        {
                            "edge_ref_id": "er-1",
                            "relationship_id": "rel-1",
                            "from_entity_id": "a",
                            "to_entity_id": "b",
                            "relationship_type": "CALLED",
                            "created_at": "2024-01-01T00:00:00Z",
                            "dataset": "live_public",
                        }
                    )
                ],
            )
        ]
    )
    queries = _patch_graph(monkeypatch, routes)

    with pytest.raises(DatasetIsolationViolationError):
        CaseWorkspace().add_relationship("case-1", "rel-1")

    assert not [q for q, _ in queries if "INCLUDES_EDGE" in q]


def test_note_about_item_from_another_dataset_is_rejected(monkeypatch):
    routes = _case_routes([("WHERE n.entity_id = $entity_id", [_Row({"dataset": "live_public"})])])
    queries = _patch_graph(monkeypatch, routes)

    with pytest.raises(DatasetIsolationViolationError):
        CaseWorkspace().add_note("case-1", "Worth a look", {"type": "entity", "id": "entity-1"})

    assert not [q for q, _ in queries if "CREATE (n:Note" in q]


# ---------------------------------------------------------------------------
# Invariant 12 — EdgeRef is reused, never created
# ---------------------------------------------------------------------------

def test_add_relationship_reuses_existing_edge_ref_and_never_creates_one(monkeypatch):
    edge_ref_row = _Row(
        {
            "edge_ref_id": "er-1",
            "relationship_id": "rel-1",
            "from_entity_id": "a",
            "to_entity_id": "b",
            "relationship_type": "CALLED",
            "created_at": "2024-01-01T00:00:00Z",
            "dataset": "synthetic_demo",
        }
    )
    routes = _case_routes(
        [("MATCH (er:EdgeRef {relationship_id: $relationship_id})", [edge_ref_row])]
    )
    queries = _patch_graph(monkeypatch, routes)

    edge_ref = CaseWorkspace().add_relationship("case-1", "rel-1")

    assert edge_ref.edge_ref_id == "er-1"
    assert edge_ref.relationship_id == "rel-1"

    written = [q for q, _ in queries if "INCLUDES_EDGE" in q and "MERGE" in q]
    assert len(written) == 1
    for query, _ in queries:
        assert "EdgeRef {" not in query or "MATCH (er:EdgeRef" in query, (
            f"Case Workspace must never create an EdgeRef: {query}"
        )


def test_add_relationship_without_edge_ref_is_a_data_integrity_error(monkeypatch):
    _patch_graph(monkeypatch, _case_routes())

    with pytest.raises(NotFoundError, match="No EdgeRef exists"):
        CaseWorkspace().add_relationship("case-1", "rel-missing")


# ---------------------------------------------------------------------------
# Notes
# ---------------------------------------------------------------------------

def test_add_note_requires_at_most_one_about_target(monkeypatch):
    _patch_graph(monkeypatch, _case_routes())

    with pytest.raises(ValidationError):
        CaseWorkspace().add_note("case-1", "text", {"type": "vehicle", "id": "x"})


def test_add_note_writes_note_and_about_edge(monkeypatch):
    routes = _case_routes([("WHERE n.entity_id = $entity_id", [_Row({"dataset": "synthetic_demo"})])])
    queries = _patch_graph(monkeypatch, routes)

    note = CaseWorkspace().add_note("case-1", "  Key link  ", {"type": "entity", "id": "entity-1"})

    assert note.text == "Key link"
    assert note.about_entity_id == "entity-1"
    assert note.about_edge_ref_id is None
    assert [q for q, _ in queries if "CREATE (n:Note" in q]
    assert [q for q, _ in queries if ":ABOUT" in q]


# ---------------------------------------------------------------------------
# G2 — summary generation and degradation
# ---------------------------------------------------------------------------

class _FakeResolver:
    def for_entity(self, entity_id):
        return []

    def for_relationship(self, relationship_id):
        return []


class _FakeLLM:
    def __init__(self, result):
        self.result = result
        self.calls = []

    def generate(self, prompt, context, options=None):
        self.calls.append((prompt, context))
        return self.result


def _detail_routes():
    return _case_routes(
        [
            (
                "INCLUDES_ENTITY",
                [
                    _Row(
                        {
                            "entity_id": "entity-1",
                            "labels": ["Person"],
                            "dataset": "synthetic_demo",
                            "display_name": "Rahul Sharma",
                            "attributes_json": "{}",
                            "resolved_from": ["m1"],
                            "resolution_method": "exact_match",
                            "created_at": "2024-01-01T00:00:00Z",
                            "updated_at": "2024-01-01T00:00:00Z",
                        }
                    )
                ],
            ),
            ("INCLUDES_EDGE", []),
            ("INCLUDES_EVIDENCE", []),
            ("MATCH (n:Note {case_id: $case_id})", []),
        ]
    )


def test_generate_summary_returns_llm_unavailable_without_fabricating(monkeypatch):
    _patch_graph(monkeypatch, _detail_routes())
    llm = _FakeLLM(LLMResultUnavailable(reason="timeout"))
    service = CaseWorkspace(resolver=_FakeResolver(), llm_client=llm)

    result = service.generate_summary("case-1")

    assert isinstance(result, CaseSummaryUnavailable)
    assert result.status == "llm_unavailable"
    assert "timeout" in result.message
    assert len(llm.calls) == 1


def test_generate_summary_passes_only_assembled_case_context(monkeypatch):
    _patch_graph(monkeypatch, _detail_routes())
    llm = _FakeLLM(LLMResultOk(text="Rahul Sharma is linked by CDR evidence."))
    service = CaseWorkspace(resolver=_FakeResolver(), llm_client=llm)

    result = service.generate_summary("case-1")

    assert isinstance(result, CaseSummaryOk)
    assert result.summary == "Rahul Sharma is linked by CDR evidence."
    _prompt, context = llm.calls[0]
    assert set(context) == {"case", "entities", "relationships", "evidence", "notes"}
    assert context["entities"][0]["display_name"] == "Rahul Sharma"
    assert context["case"]["case_id"] == "case-1"
