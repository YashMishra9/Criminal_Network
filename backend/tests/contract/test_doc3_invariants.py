"""Behavioral checks for the 16 DOC3 §15 contract invariants.

These tests exercise production services with in-memory graph/LLM test doubles.
Neo4j-backed behavior remains covered by the separately gated integration tests.
"""

from __future__ import annotations

import asyncio
import os
from contextlib import contextmanager
from unittest.mock import MagicMock, patch

import pytest
from pydantic import ValidationError

from app.analytics.service import AnalyticsService
from app.ask.narrator import DISCLAIMER, NarrationInput, Narrator
from app.ask.service import GraphQueryResult
from app.ask.query_generator import GeneratedQuery
from app.ask.validator import CypherValidator, ValidationFailed
from app.cases.workspace import CaseWorkspace
from app.config import Config
from app.contracts.analytics import AnalyticsRequest
from app.contracts.case import Case
from app.contracts.entity import CanonicalEntity
from app.contracts.errors import DatasetIsolationViolationError
from app.contracts.evidence import Evidence
from app.contracts.finding import Finding, INVESTIGATIVE_LEAD_DISCLAIMER
from app.contracts.mention import EntityMention
from app.contracts.raw_record import RawRecord
from app.contracts.relationship import Relationship
from app.extraction.extractor import Extractor
from app.extraction.llm_extractor import LLMExtractor
from app.evidence.resolver import EvidenceResolver
from app.graph.write_layer import write_entity, write_relationship
from app.ingestion.orchestrator import IngestionOrchestrator
from app.ingestion.synthetic_adapter import SyntheticAdapter
from app.llm.client import LLMClient, LLMResultOk
from app.patterns.engine import persist_findings
from app.resolution.resolver import BatchResolver


_NOW = "2024-01-01T00:00:00Z"


def _entity(
    entity_id: str = "entity-1",
    entity_type: str = "Person",
    dataset: str = "synthetic_demo",
) -> CanonicalEntity:
    return CanonicalEntity(
        entity_id=entity_id,
        entity_type=entity_type,
        dataset=dataset,
        display_name="Test entity",
        attributes={},
        resolved_from=["mention-1"],
        resolution_method="exact_match",
        created_at=_NOW,
        updated_at=_NOW,
    )


def _relationship(
    *,
    relationship_id: str = "relationship-1",
    evidence_ids: list[str] | None = None,
    dataset: str = "synthetic_demo",
) -> Relationship:
    return Relationship(
        relationship_id=relationship_id,
        relationship_type="CALLED",
        from_entity_id="entity-1",
        to_entity_id="entity-2",
        dataset=dataset,
        attributes={},
        valid_from=_NOW,
        evidence_ids=["evidence-1"] if evidence_ids is None else evidence_ids,
        created_at=_NOW,
        updated_at=_NOW,
    )


def _session_for_workspace(monkeypatch, results):
    class Result:
        def __init__(self, value):
            self.value = value

        def single(self):
            if isinstance(self.value, list):
                return self.value[0] if self.value else None
            return self.value

        def __iter__(self):
            return iter(self.value if isinstance(self.value, list) else [])

    transaction = MagicMock()
    transaction.run.side_effect = [
        Result(value) for value in results
    ]
    session = MagicMock()
    session.execute_write.side_effect = lambda callback, *args: callback(
        transaction, *args
    )

    @contextmanager
    def get_session():
        yield session

    monkeypatch.setattr("app.cases.workspace.get_session", get_session)
    return transaction


def test_invariant_01_graph_write_rejects_relationship_without_evidence():
    with patch("app.graph.write_layer.get_session") as get_session:
        with pytest.raises(ValueError, match="evidence_list is empty"):
            write_relationship(
                _relationship(evidence_ids=[]),
                evidence_list=[],
            )
    get_session.assert_not_called()


def test_invariant_02_resolution_analytics_and_ask_are_dataset_scoped():
    mentions = [
        EntityMention(
            mention_id="mention-synthetic",
            record_id="record-synthetic",
            dataset="synthetic_demo",
            entity_type="Phone",
            raw_text="9876543210",
            extraction_method="regex",
        ),
        EntityMention(
            mention_id="mention-live",
            record_id="record-live",
            dataset="live_public",
            entity_type="Phone",
            raw_text="9876543210",
            extraction_method="regex",
        ),
    ]
    with pytest.raises(ValueError, match="dataset isolation"):
        BatchResolver().resolve(mentions, "synthetic_demo")

    request = AnalyticsRequest(dataset="synthetic_demo", algorithms=["degree"])
    with pytest.raises(ValueError, match="across datasets"):
        AnalyticsService().compute_analytics(
            request,
            relationships=[
                {
                    "relationship_id": "live-edge",
                    "from_entity_id": "a",
                    "to_entity_id": "b",
                    "dataset": "live_public",
                }
            ],
        )

    query = GeneratedQuery(
        cypher="MATCH (n:Person {dataset: 'live_public'}) RETURN n",
        parameters={},
        generated_by="llm",
    )
    result = CypherValidator().validate(query, dataset="synthetic_demo")
    assert isinstance(result, ValidationFailed)
    assert result.rule == 5


def test_invariant_03_narrator_receives_only_question_and_graph_result():
    graph_result = GraphQueryResult(
        entities=[_entity()],
        relationships=[],
        paths=[],
    )
    llm = MagicMock()
    llm.generate.return_value = LLMResultOk(
        text=f"Test entity is in the graph. {DISCLAIMER}"
    )

    result = Narrator(llm).narrate(
        NarrationInput(question="Who is present?", query_result=graph_result)
    )

    assert "Test entity" in result.narration
    context = llm.generate.call_args.kwargs["context"]
    assert set(context) == {"instruction", "query_result"}
    assert "Test entity" in str(context["query_result"])
    assert "unprovided entity" not in str(context["query_result"])


def test_invariant_04_core_extraction_completes_when_llm_is_unavailable():
    provider = MagicMock()
    provider.call.side_effect = RuntimeError("provider unavailable")
    extractor = Extractor(
        llm_extractor=LLMExtractor(llm_client=LLMClient(provider=provider))
    )
    record = RawRecord(
        record_id="record-1",
        dataset="synthetic_demo",
        source_type="FIR",
        source_adapter_id="fixture",
        occurred_at=_NOW,
        ingested_at=_NOW,
        payload={"accused": [{"name": "Rahul Sharma"}]},
        payload_text=(
            "The accused Rahul Sharma was identified in the report and described "
            "in detail for extraction."
        ),
    )

    result = extractor.extract_one(record)

    assert any(entity.raw_text == "Rahul Sharma" for entity in result.entities)
    assert all(entity.extraction_method != "llm" for entity in result.entities)


def test_invariant_05_finding_persistence_keeps_exact_disclaimer(monkeypatch):
    queries = []

    class Result:
        def __init__(self, record=None):
            self.record = record

        def single(self):
            return self.record

        def consume(self):
            return None

    class Transaction:
        def run(self, query, params):
            queries.append((query, params))
            if "RETURN collect(DISTINCT" in query:
                return Result({"ids": params["ids"]})
            if "MERGE (finding:Finding" in query:
                return Result({"finding_id": params["candidate_finding_id"]})
            return Result()

    class Session:
        def execute_write(self, callback, finding):
            return callback(Transaction(), finding)

    @contextmanager
    def get_session():
        yield Session()

    monkeypatch.setattr("app.patterns.engine.get_session", get_session)
    finding = Finding(
        finding_id="finding-1",
        dataset="synthetic_demo",
        rule_id="fixture_rule",
        rule_name="Fixture rule",
        subject_entity_ids=["entity-1"],
        subject_relationship_ids=[],
        explanation="A source-backed pattern.",
        triggering_values={},
        evidence_ids=["evidence-1"],
        detected_at=_NOW,
    )

    persisted = persist_findings([finding])

    assert persisted[0].disclaimer == INVESTIGATIVE_LEAD_DISCLAIMER
    upsert_params = next(
        params for query, params in queries if "MERGE (finding:Finding" in query
    )
    assert upsert_params["disclaimer"] == (
        "This is an investigative lead, not evidence of wrongdoing."
    )


def test_invariant_06_entity_evidence_uses_resolution_decision_provenance():
    evidence_row = {
        "evidence_id": "evidence-1",
        "dataset": "synthetic_demo",
        "source_id": "record-1",
        "source_type": "FIR",
        "record_timestamp": _NOW,
        "ingested_at": _NOW,
        "snippet": "source excerpt",
        "pointer_json": None,
    }
    session = MagicMock()
    session.run.return_value = iter([evidence_row])
    session_context = MagicMock()
    session_context.__enter__.return_value = session
    session_context.__exit__.return_value = False

    with patch("app.evidence.resolver.get_session", return_value=session_context):
        evidence = EvidenceResolver().for_entity("entity-1")

    query = session.run.call_args.args[0]
    assert "RESOLVED_FROM" in query and "BASED_ON" in query
    assert evidence == [
        Evidence(
            evidence_id="evidence-1",
            dataset="synthetic_demo",
            source_id="record-1",
            source_type="FIR",
            record_timestamp=_NOW,
            ingested_at=_NOW,
            snippet="source excerpt",
            pointer=None,
        )
    ]


def test_invariant_07_default_ingestion_runs_without_live_adapter():
    with patch.dict(os.environ, {}, clear=True):
        config = Config()
    assert config.LIVE_ADAPTER_ENABLED is False

    root = os.path.abspath(os.path.join(os.path.dirname(__file__), "../../.."))
    adapter = SyntheticAdapter(base_path=os.path.join(root, "data", "synthetic"))
    received = []
    orchestrator = IngestionOrchestrator(
        synthetic_adapter=adapter,
        consumer=received.extend,
        live_adapter=None,
        live_adapter_enabled=config.LIVE_ADAPTER_ENABLED,
    )

    counts = orchestrator.run()

    assert counts == {"synthetic_demo": 31, "live_public": 0}
    assert received and all(record.dataset == "synthetic_demo" for record in received)


def test_invariant_08_adapters_handoff_records_to_pipeline_consumer():
    adapter = MagicMock()
    adapter.fetch_batch.return_value = [
        RawRecord(
            record_id="record-1",
            dataset="synthetic_demo",
            source_type="FIR",
            source_adapter_id="fixture",
            ingested_at=_NOW,
            payload={},
        )
    ]
    received = []
    orchestrator = IngestionOrchestrator(
        synthetic_adapter=adapter,
        consumer=received.extend,
        live_adapter_enabled=False,
    )

    assert orchestrator.run_batch() == 1
    adapter.fetch_batch.assert_called_once_with()
    assert [record.record_id for record in received] == ["record-1"]


def test_invariant_09_graph_write_keeps_assigned_entity_id():
    entity = _entity(entity_id="stable-entity-id")
    result = MagicMock()
    session = MagicMock()
    session.run.return_value = result
    session_context = MagicMock()
    session_context.__enter__.return_value = session
    session_context.__exit__.return_value = False

    with patch("app.graph.write_layer.get_session", return_value=session_context):
        write_entity(entity)

    query, params = session.run.call_args.args
    assert "MERGE (n:Person {entity_id: $entity_id})" in query
    assert params["entity_id"] == "stable-entity-id"
    assert "n.entity_id" not in query


def test_invariant_10_case_api_uses_case_workspace_interface(monkeypatch):
    from app.api import cases as cases_api

    workspace = MagicMock()
    monkeypatch.setattr(cases_api, "case_workspace", workspace)

    response = asyncio.run(
        cases_api.add_entity_to_case(
            "case-1", cases_api.AddEntityRequest(entity_id="entity-1")
        )
    )

    workspace.add_entity.assert_called_once_with("case-1", "entity-1")
    assert response.status_code == 204


@pytest.mark.parametrize(
    ("method", "results"),
    [
        ("add_entity", [{"dataset": "synthetic_demo"}, {"dataset": "live_public"}]),
        (
            "add_relationship",
            [
                {"dataset": "synthetic_demo"},
                [{"relationship_id": "relationship-1", "dataset": "live_public"}],
            ],
        ),
        ("add_evidence", [{"dataset": "synthetic_demo"}, {"dataset": "live_public"}]),
    ],
)
def test_invariant_11_case_rejects_cross_dataset_associations(
    monkeypatch, method, results
):
    transaction = _session_for_workspace(monkeypatch, results)
    workspace = CaseWorkspace()
    item_id = (
        "entity-1"
        if method == "add_entity"
        else "relationship-1"
        if method == "add_relationship"
        else "evidence-1"
    )

    with pytest.raises(DatasetIsolationViolationError):
        getattr(workspace, method)("case-1", item_id)

    assert not any(
        "MERGE (c)-[" in call.args[0]
        for call in transaction.run.call_args_list
    )


def test_invariant_12_repeated_relationship_write_reuses_same_edgeref():
    result = MagicMock()
    result.single.return_value = {"actual_edge_ref_id": "stable-edge-ref"}
    session = MagicMock()
    session.run.return_value = result
    session_context = MagicMock()
    session_context.__enter__.return_value = session
    session_context.__exit__.return_value = False
    relationship = _relationship()
    evidence = Evidence(
        evidence_id="evidence-1",
        dataset="synthetic_demo",
        source_id="record-1",
        source_type="FIR",
        ingested_at=_NOW,
    )

    with patch("app.graph.write_layer.get_session", return_value=session_context):
        first = write_relationship(relationship, [evidence])
        second = write_relationship(relationship, [evidence])

    assert first.edge_ref_id == second.edge_ref_id == "stable-edge-ref"
    relationship_query = session.run.call_args_list[0].args[0]
    assert "MERGE (er:EdgeRef {relationship_id: $relationship_id})" in relationship_query


def test_invariant_13_cypher_validator_rejects_all_procedure_calls():
    query = GeneratedQuery(
        cypher="CALL apoc.meta.schema() YIELD value RETURN value",
        parameters={},
        generated_by="llm",
    )

    result = CypherValidator().validate(query, dataset="synthetic_demo")

    assert isinstance(result, ValidationFailed)
    assert result.rule == 2


def test_invariant_14_temporal_visibility_uses_relationship_boundaries():
    from app.graph.queries import is_entity_visible, is_relationship_visible

    assert is_relationship_visible(_NOW, None, _NOW)
    assert not is_relationship_visible("2024-02-01T00:00:00Z", None, _NOW)
    assert is_entity_visible(
        has_visible_relationship=False,
        total_dataset_relationships=0,
    )
    assert not is_entity_visible(
        has_visible_relationship=False,
        total_dataset_relationships=1,
    )


def test_invariant_15_finding_upsert_preserves_identity_on_rerun(monkeypatch):
    findings = {}

    class Result:
        def __init__(self, record=None):
            self.record = record

        def single(self):
            return self.record

        def consume(self):
            return None

    class Transaction:
        def run(self, query, params):
            if "RETURN collect(DISTINCT" in query:
                return Result({"ids": params["ids"]})
            if "MERGE (finding:Finding" in query:
                identity = (
                    params["rule_id"],
                    params["dataset"],
                    tuple(params["subject_entity_ids"]),
                    tuple(params["subject_relationship_ids"]),
                )
                saved = findings.setdefault(
                    identity, {"finding_id": params["candidate_finding_id"]}
                )
                saved.update(params)
                return Result({"finding_id": saved["finding_id"]})
            return Result()

    class Session:
        def execute_write(self, callback, finding):
            return callback(Transaction(), finding)

    @contextmanager
    def get_session():
        yield Session()

    monkeypatch.setattr("app.patterns.engine.get_session", get_session)

    def finding(candidate_id: str, explanation: str) -> Finding:
        return Finding(
            finding_id=candidate_id,
            dataset="synthetic_demo",
            rule_id="stable-rule",
            rule_name="Stable rule",
            subject_entity_ids=["entity-1"],
            subject_relationship_ids=[],
            explanation=explanation,
            triggering_values={},
            evidence_ids=["evidence-1"],
            detected_at=_NOW,
        )

    first = persist_findings([finding("candidate-1", "Initial.")])[0]
    second = persist_findings([finding("candidate-2", "Updated.")])[0]

    assert first.finding_id == second.finding_id == "candidate-1"
    assert len(findings) == 1
    assert next(iter(findings.values()))["explanation"] == "Updated."


def test_invariant_16_case_is_not_a_canonical_entity():
    with pytest.raises(ValidationError):
        _entity(entity_type="Case")

    case = Case(
        case_id="case-1",
        title="Investigation",
        status="open",
        dataset="synthetic_demo",
        created_at=_NOW,
        updated_at=_NOW,
    )
    assert case.case_id == "case-1"
    assert not isinstance(case, CanonicalEntity)
