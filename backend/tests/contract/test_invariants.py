"""H4 — cross-track contract tests for the DOC3 §15 invariants.

One test (or group) per invariant that can be verified mechanically. Invariants
that are process rules rather than machine-checkable properties (10, and the
"LLM first attempts regex" part of §4) are not asserted here; the ones that can
be checked are checked directly rather than by inspecting other tracks' code.
"""

from __future__ import annotations

import inspect
from pathlib import Path

import pytest

from app.analytics.service import AnalyticsService
from app.contracts.analytics import AnalyticsRequest
from app.contracts.evidence import Evidence
from app.contracts.finding import INVESTIGATIVE_LEAD_DISCLAIMER, Finding
from app.contracts.mention import EntityType
from app.contracts.relationship import Relationship
from app.evidence.resolver import EvidenceResolver
from app.graph.write_layer import write_relationship
from app.patterns.engine import _normalized_finding

_BACKEND = Path(__file__).resolve().parents[2]  # backend/
_APP = _BACKEND / "app"


def _source(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _relationship(evidence_ids):
    return Relationship(
        relationship_id="rel-1",
        relationship_type="CALLED",
        from_entity_id="a",
        to_entity_id="b",
        dataset="synthetic_demo",
        attributes={},
        valid_from="2024-01-01T00:00:00Z",
        evidence_ids=evidence_ids,
        created_at="2024-01-01T00:00:00Z",
        updated_at="2024-01-01T00:00:00Z",
    )


def _finding(evidence_ids, disclaimer=INVESTIGATIVE_LEAD_DISCLAIMER):
    return Finding(
        finding_id="finding-1",
        dataset="synthetic_demo",
        rule_id="frequency_v1",
        rule_name="Frequency",
        subject_entity_ids=["a"],
        subject_relationship_ids=[],
        explanation="17 calls in 4 days.",
        triggering_values={"call_count": 17},
        evidence_ids=evidence_ids,
        disclaimer=disclaimer,
        detected_at="2024-01-01T00:00:00Z",
    )


# ---------------------------------------------------------------------------
# Invariant 1 — no relationship or finding without evidence
# ---------------------------------------------------------------------------

def test_relationship_without_evidence_is_rejected_before_any_write():
    with pytest.raises(ValueError, match="Contract Invariant 1"):
        write_relationship(_relationship([]), evidence_list=[])


def test_finding_without_evidence_is_rejected_by_persistence():
    with pytest.raises(ValueError, match="at least one evidence_id"):
        _normalized_finding(_finding([]))


# ---------------------------------------------------------------------------
# Invariant 2 — no cross-dataset merging
# ---------------------------------------------------------------------------

def test_analytics_rejects_mixed_datasets():
    relationships = [
        {
            "relationship_id": "rel-1",
            "from_entity_id": "a",
            "to_entity_id": "b",
            "dataset": "live_public",
            "valid_from": "2024-01-01T00:00:00Z",
            "valid_to": None,
        }
    ]
    request = AnalyticsRequest(dataset="synthetic_demo", algorithms=["degree"])

    with pytest.raises(ValueError, match="Contract Invariant 2"):
        AnalyticsService().compute(request, relationships=relationships)


def test_finding_persistence_rejects_a_mixed_batch():
    from app.patterns.engine import persist_findings

    other = _finding(["ev-1"]).model_copy(update={"dataset": "live_public"})
    with pytest.raises(ValueError, match="exactly one dataset"):
        persist_findings([_finding(["ev-1"]), other])


# ---------------------------------------------------------------------------
# Invariant 3 — the LLM never originates a factual claim
# ---------------------------------------------------------------------------

def test_narrator_has_no_graph_access():
    """The narration step must be given query results, never the graph itself."""
    source = _source(_APP / "ask" / "narrator.py")
    assert "get_session" not in source
    assert "write_layer" not in source


def test_generated_cypher_cannot_reach_the_executor_unvalidated():
    from app.ask.query_generator import GeneratedQuery
    from app.ask.service import QueryExecutor

    with pytest.raises(TypeError):
        QueryExecutor().execute(GeneratedQuery(cypher="MATCH (n) RETURN n", parameters={}))

    # And the Ask flow validates before it executes.
    source = _source(_APP / "api" / "ask.py")
    assert source.index("self._validator.validate(") < source.index("self._executor.execute(")


# ---------------------------------------------------------------------------
# Invariant 4 — the LLM's absence never blocks core functionality
# ---------------------------------------------------------------------------

def test_core_pipeline_never_imports_the_llm_client():
    for module in ("ingestion/pipeline.py", "ingestion/synthetic_adapter.py", "patterns/engine.py",
                   "analytics/service.py", "resolution/resolver.py", "graph/write_layer.py"):
        source = _source(_APP / module)
        assert "app.llm" not in source, f"{module} must not depend on the LLM (Invariant 4)"


def test_ingestion_pipeline_extracts_without_the_llm(monkeypatch):
    from app.ingestion import pipeline

    captured = {}

    class _StubExtractor:
        def extract_one(self, record):
            raise AssertionError("no records in this test")

    def fake_build_extractor(with_llm=True):
        captured["with_llm"] = with_llm
        return _StubExtractor()

    monkeypatch.setattr(pipeline, "build_extractor", fake_build_extractor)
    pipeline.ingest_records([], dataset="synthetic_demo")

    # No records → the extractor is never built; the guarantee is that when it is,
    # it is built LLM-free. Check the call site instead.
    source = _source(_APP / "ingestion" / "pipeline.py")
    assert "build_extractor(with_llm=False)" in source


# ---------------------------------------------------------------------------
# Invariant 5 — the investigative-lead disclaimer, unmodified
# ---------------------------------------------------------------------------

def test_disclaimer_is_the_exact_doc3_literal():
    assert INVESTIGATIVE_LEAD_DISCLAIMER == (
        "This is an investigative lead, not evidence of wrongdoing."
    )


def test_a_reworded_disclaimer_cannot_be_persisted():
    with pytest.raises(ValueError):
        _finding(["ev-1"], disclaimer="This proves wrongdoing.")


# ---------------------------------------------------------------------------
# Invariant 6 — provenance is queryable graph structure
# ---------------------------------------------------------------------------

def test_evidence_resolver_exposes_all_five_documented_methods():
    for method in (
        "for_entity",
        "for_relationship",
        "for_finding",
        "for_resolution_decision",
        "for_case_item",
    ):
        assert callable(getattr(EvidenceResolver, method)), f"EvidenceResolver.{method} missing"


# ---------------------------------------------------------------------------
# Invariant 7 — the live adapter is never a demo dependency
# ---------------------------------------------------------------------------

def test_live_adapter_is_disabled_by_default():
    from app.config import Config

    assert Config().LIVE_ADAPTER_ENABLED is False


def test_core_modules_do_not_import_the_live_adapter():
    for module in ("ingestion/synthetic_adapter.py", "ingestion/pipeline.py",
                   "resolution/resolver.py", "graph/write_layer.py"):
        assert "live_public_adapter" not in _source(_APP / module)


# ---------------------------------------------------------------------------
# Invariant 8 — adapters never write to the graph
# ---------------------------------------------------------------------------

def test_adapters_never_touch_the_graph():
    for module in ("ingestion/adapter_base.py", "ingestion/synthetic_adapter.py",
                   "ingestion/live_public_adapter.py", "ingestion/orchestrator.py"):
        source = _source(_APP / module)
        assert "graph.write_layer" not in source, f"{module} must not write to the graph"
        assert "get_session" not in source, f"{module} must not open a Neo4j session"


# ---------------------------------------------------------------------------
# Invariant 13 — CALL is forbidden in Ask-the-Network Cypher
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "cypher",
    [
        "MATCH (n:Person) CALL db.labels() YIELD label RETURN label",
        "CALL apoc.cypher.run('MATCH (n) RETURN n', {}) YIELD value RETURN value",
        "MATCH (n:Person) CALL { MATCH (m) RETURN m } RETURN n",
    ],
)
def test_cypher_validator_rejects_every_call_form(cypher):
    from app.ask.query_generator import GeneratedQuery
    from app.ask.validator import CypherValidator, ValidationFailed

    result = CypherValidator().validate(GeneratedQuery(cypher=cypher, parameters={}))
    assert isinstance(result, ValidationFailed)


# ---------------------------------------------------------------------------
# Invariant 14 — one as_of rule, implemented once
# ---------------------------------------------------------------------------

def test_as_of_rule_is_defined_once_and_imported_wherever_it_is_used():
    owners = []
    for path in _APP.rglob("*.py"):
        source = _source(path)
        if "def relationship_visibility_clause" in source or "def is_relationship_visible" in source:
            owners.append(path.relative_to(_APP).as_posix())

    assert owners == ["graph/queries.py"], (
        f"the as_of predicate must be defined only in graph/queries.py, found in: {owners}"
    )

    # Every component that filters by as_of reuses C5 rather than reimplementing it.
    for module in ("analytics/service.py", "api/graph.py"):
        assert "from app.graph.queries import" in _source(_APP / module), module
    for rule in (_APP / "patterns" / "rules").glob("*.py"):
        if "as_of" in _source(rule):
            assert "from app.graph.queries import" in _source(rule), rule.name


# ---------------------------------------------------------------------------
# Invariant 16 — Case is never a CanonicalEntity
# ---------------------------------------------------------------------------

def test_case_is_not_an_entity_type():
    assert "Case" not in EntityType.__args__
