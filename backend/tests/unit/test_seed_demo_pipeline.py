"""Offline mocked coverage for the complete H3 orchestration-to-write path."""

import importlib.util
import sys
from pathlib import Path
from unittest.mock import Mock

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[3]
_BACKEND = str(_REPO_ROOT / "backend")
if _BACKEND not in sys.path:
    sys.path.insert(0, _BACKEND)


def _load_seed_demo():
    seed_path = _REPO_ROOT / "scripts" / "seed_demo.py"
    spec = importlib.util.spec_from_file_location("seed_demo_pipeline_test", seed_path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class _SyntheticAdapter:
    def __init__(self, record):
        self.record = record
        self.fetch_calls = 0

    def descriptor(self):
        from app.contracts.raw_record import AdapterDescriptor

        return AdapterDescriptor(
            adapter_id="synthetic_v1",
            source_type="synthetic",
            dataset="synthetic_demo",
            mode="batch",
            enabled=True,
        )

    def fetch_batch(self):
        self.fetch_calls += 1
        return [self.record]


def _configured_pipeline(monkeypatch, *, dataset="synthetic_demo", write_failure=None):
    from app.contracts.entity import CanonicalEntity
    from app.contracts.evidence import Evidence
    from app.contracts.mention import EntityMention, RelationshipMention
    from app.contracts.raw_record import RawRecord
    from app.contracts.resolution import ResolutionDecision
    from app.extraction.extractor import ExtractionResult
    from app.resolution.resolver import ResolutionResult

    module = _load_seed_demo()
    timestamp = "2025-01-01T00:00:00Z"
    record = RawRecord(
        record_id="fir_pipeline_test",
        dataset=dataset,
        source_type="FIR",
        source_adapter_id="synthetic_v1",
        ingested_at=timestamp,
        occurred_at=timestamp,
        payload={"text": "Test person owns phone."},
        payload_text="Test person owns phone.",
    )
    person_mention = EntityMention(
        mention_id="mention-person",
        record_id=record.record_id,
        dataset="synthetic_demo",
        entity_type="Person",
        raw_text="Test Person",
        extraction_method="regex",
    )
    phone_mention = EntityMention(
        mention_id="mention-phone",
        record_id=record.record_id,
        dataset="synthetic_demo",
        entity_type="Phone",
        raw_text="+911234567890",
        extraction_method="regex",
    )
    relationship_mention = RelationshipMention(
        relationship_mention_id="relationship-mention-owns",
        record_id=record.record_id,
        dataset="synthetic_demo",
        relationship_type="OWNS",
        from_mention_id=person_mention.mention_id,
        to_mention_id=phone_mention.mention_id,
        extraction_method="regex",
    )
    extraction_result = ExtractionResult(
        record_id=record.record_id,
        entities=[person_mention, phone_mention],
        relationships=[relationship_mention],
    )

    person = CanonicalEntity(
        entity_id="canonical-person",
        entity_type="Person",
        dataset="synthetic_demo",
        display_name="Test Person",
        resolved_from=[person_mention.mention_id],
        resolution_method="exact_match",
        created_at=timestamp,
        updated_at=timestamp,
    )
    phone = CanonicalEntity(
        entity_id="canonical-phone",
        entity_type="Phone",
        dataset="synthetic_demo",
        display_name="+911234567890",
        resolved_from=[phone_mention.mention_id],
        resolution_method="exact_match",
        created_at=timestamp,
        updated_at=timestamp,
    )
    decisions = [
        ResolutionDecision(
            decision_id="decision-person",
            entity_id=person.entity_id,
            mention_ids=[person_mention.mention_id],
            source_record_ids=[record.record_id],
            outcome="merged",
            method="exact_match",
            matched_on=["singleton"],
            score=1,
            decided_at=timestamp,
        ),
        ResolutionDecision(
            decision_id="decision-phone",
            entity_id=phone.entity_id,
            mention_ids=[phone_mention.mention_id],
            source_record_ids=[record.record_id],
            outcome="merged",
            method="exact_match",
            matched_on=["singleton"],
            score=1,
            decided_at=timestamp,
        ),
    ]
    evidence = Evidence(
        evidence_id="evidence-pipeline-test",
        dataset="synthetic_demo",
        source_id=record.record_id,
        source_type=record.source_type,
        record_timestamp=record.occurred_at,
        ingested_at=record.ingested_at,
        snippet=record.payload_text,
    )

    adapter = _SyntheticAdapter(record)
    extractor = Mock()
    extractor.extract_one.return_value = extraction_result
    resolver = Mock()
    resolver.resolve.return_value = ResolutionResult(
        entities=[person, phone],
        decisions=decisions,
    )
    writes = {
        "evidence": Mock(side_effect=lambda item: item),
        "entity": Mock(),
        "decision": Mock(),
        "relationship": Mock(side_effect=write_failure),
    }

    monkeypatch.setattr(module, "health_check", lambda: True)
    monkeypatch.setattr(module, "apply_schema", Mock())
    monkeypatch.setattr(module, "SyntheticAdapter", lambda: adapter)
    monkeypatch.setattr(module, "build_extractor", lambda *, with_llm: extractor)
    monkeypatch.setattr(module, "BatchResolver", lambda: resolver)
    monkeypatch.setattr(
        module,
        "evidence_from_raw_record",
        Mock(return_value=evidence),
    )
    monkeypatch.setattr(module, "write_evidence", writes["evidence"])
    monkeypatch.setattr(module, "write_entity", writes["entity"])
    monkeypatch.setattr(module, "write_resolution_decision", writes["decision"])
    monkeypatch.setattr(module, "write_relationship", writes["relationship"])

    return module, record, adapter, extractor, resolver, writes, evidence


def test_seed_runs_b4_to_c2_c3_with_stable_provenance_and_isolation(monkeypatch):
    module, record, adapter, extractor, resolver, writes, evidence = (
        _configured_pipeline(monkeypatch)
    )

    module.seed()

    assert adapter.fetch_calls == 1
    extractor.extract_one.assert_called_once_with(record)
    resolver.resolve.assert_called_once()
    assert resolver.resolve.call_args.kwargs == {"dataset": "synthetic_demo"}
    assert writes["evidence"].call_count == 1
    assert writes["entity"].call_count == 2
    assert writes["decision"].call_count == 2
    assert writes["relationship"].call_count == 1

    relationship = writes["relationship"].call_args.args[0]
    assert relationship.dataset == "synthetic_demo"
    assert relationship.from_entity_id == "canonical-person"
    assert relationship.to_entity_id == "canonical-phone"
    assert relationship.evidence_ids == [evidence.evidence_id]
    assert writes["relationship"].call_args.kwargs["evidence_list"] == [evidence]

    first_relationship_id = relationship.relationship_id
    module.seed()

    second_relationship = writes["relationship"].call_args.args[0]
    assert second_relationship.relationship_id == first_relationship_id
    assert second_relationship.evidence_ids == [evidence.evidence_id]


def test_seed_rejects_live_dataset_before_extraction_or_writes(monkeypatch):
    module, _, _, extractor, _, writes, _ = _configured_pipeline(
        monkeypatch,
        dataset="live_public",
    )

    with pytest.raises(ValueError, match="accepts only 'synthetic_demo'"):
        module.seed()

    extractor.extract_one.assert_not_called()
    for write in writes.values():
        write.assert_not_called()


def test_seed_propagates_graph_write_failure(monkeypatch):
    module, _, _, _, _, writes, _ = _configured_pipeline(
        monkeypatch,
        write_failure=RuntimeError("Neo4j write failed"),
    )

    with pytest.raises(RuntimeError, match="Neo4j write failed"):
        module.seed()

    writes["relationship"].assert_called_once()
