from unittest.mock import MagicMock

import pytest

from app.cases.workspace import (
    CaseSummaryOk,
    CaseSummaryUnavailable,
    CaseWorkspace,
)
from app.contracts.errors import DatasetIsolationViolationError, NotFoundError
from app.contracts.evidence import Evidence
from app.llm.client import LLMResultOk, LLMResultUnavailable

DISCLAIMER = "This is an investigative lead, not evidence of wrongdoing."


class _Result:
    def __init__(self, record=None, records=()):
        self.record = record
        self.records = list(records)

    def single(self):
        return self.record

    def data(self):
        return self.records


def _snapshot_transaction(*, entity_dataset="synthetic_demo", include_items=True):
    case = {
        "case_id": "case-1",
        "title": "Operation Apex",
        "status": "open",
        "dataset": "synthetic_demo",
        "created_at": "2024-01-01T00:00:00Z",
        "updated_at": "2024-01-01T00:00:00Z",
    }
    if not include_items:
        results = [
            _Result(record=case),
            _Result(records=[]),
            _Result(records=[]),
            _Result(records=[]),
            _Result(records=[]),
        ]
    else:
        entity = {
            "case_dataset": "synthetic_demo",
            "item_dataset": entity_dataset,
            "entity_type": "Person",
            "entity_id": "entity-1",
            "display_name": "Asha",
            "attributes_json": "{}",
            "resolved_from": ["mention-1"],
            "resolution_method": "exact_match",
            "created_at": "2024-01-01T00:00:00Z",
            "updated_at": "2024-01-01T00:00:00Z",
        }
        relationship = {
            "case_dataset": "synthetic_demo",
            "edge_ref_dataset": "synthetic_demo",
            "edge_ref_id": "edge-1",
            "edge_relationship_id": "rel-1",
            "edge_from_entity_id": "entity-1",
            "edge_to_entity_id": "entity-2",
            "edge_relationship_type": "CALLED",
            "edge_created_at": "2024-01-01T00:00:00Z",
            "relationship_id": "rel-1",
            "relationship_type": "CALLED",
            "relationship_dataset": "synthetic_demo",
            "from_entity_id": "entity-1",
            "to_entity_id": "entity-2",
            "attributes_json": "{}",
            "valid_from": "2024-01-01T00:00:00Z",
            "valid_to": None,
            "evidence_ids": ["evidence-1"],
            "created_at": "2024-01-01T00:00:00Z",
            "updated_at": "2024-01-01T00:00:00Z",
        }
        note = {
            "case_dataset": "synthetic_demo",
            "note_id": "note-1",
            "case_id": "case-1",
            "text": "Check the source record.",
            "created_at": "2024-01-02T00:00:00Z",
            "target_dataset": None,
            "about_entity_id": None,
            "about_edge_ref_id": None,
            "about_evidence_id": None,
        }
        results = [
            _Result(record=case),
            _Result(records=[entity]),
            _Result(records=[relationship]),
            _Result(records=[note]),
            _Result(records=[]),
        ]
    tx = MagicMock()
    tx.run.side_effect = results
    return tx


def _evidence(evidence_id="evidence-1"):
    return Evidence(
        evidence_id=evidence_id,
        dataset="synthetic_demo",
        source_id="source-1",
        source_type="FIR",
        ingested_at="2024-01-01T00:00:00Z",
        snippet="A source record excerpt.",
    )


def _patch_summary_dependencies(monkeypatch, workspace, tx, llm_result, evidence_result):
    monkeypatch.setattr(workspace, "_execute_read", lambda callback: callback(tx))
    resolver = MagicMock(side_effect=evidence_result)
    monkeypatch.setattr("app.cases.workspace.evidence_resolver.for_case_item", resolver)
    llm_client = MagicMock()
    llm_client.generate.return_value = llm_result
    get_llm_client = MagicMock(return_value=llm_client)
    monkeypatch.setattr("app.cases.workspace.get_llm_client", get_llm_client)
    return resolver, llm_client


def test_generate_summary_uses_case_items_and_resolved_evidence(monkeypatch):
    workspace = CaseWorkspace()
    tx = _snapshot_transaction()
    evidence = _evidence()
    resolver, llm_client = _patch_summary_dependencies(
        monkeypatch,
        workspace,
        tx,
        LLMResultOk(text="The case materials show a documented connection."),
        [
            [evidence],
            [evidence],
        ],
    )

    result = workspace.generate_summary("case-1")

    assert isinstance(result, CaseSummaryOk)
    assert result.status == "ok"
    assert result.summary.endswith(DISCLAIMER)
    llm_client.generate.assert_called_once()
    prompt = llm_client.generate.call_args.kwargs["prompt"]
    context = llm_client.generate.call_args.kwargs["context"]
    assert DISCLAIMER in prompt
    assert context["case"]["case_id"] == "case-1"
    assert context["entities"][0]["entity"]["entity_id"] == "entity-1"
    assert context["entities"][0]["evidence"][0]["evidence_id"] == "evidence-1"
    assert context["relationships"][0]["relationship"]["relationship_id"] == "rel-1"
    assert context["relationships"][0]["evidence"][0]["source_id"] == "source-1"
    assert context["notes"][0]["text"] == "Check the source record."
    assert "cypher" not in context
    assert resolver.call_count == 2


def test_generate_summary_returns_typed_unavailable_without_mutating_case(
    monkeypatch,
):
    workspace = CaseWorkspace()
    tx = _snapshot_transaction(include_items=False)
    _, llm_client = _patch_summary_dependencies(
        monkeypatch,
        workspace,
        tx,
        LLMResultUnavailable(reason="provider_error"),
        [],
    )

    result = workspace.generate_summary("case-1")

    assert isinstance(result, CaseSummaryUnavailable)
    assert result.status == "llm_unavailable"
    assert result.message
    assert tx.run.call_count == 5
    assert all(
        not any(token in call.args[0].upper() for token in ("CREATE ", "MERGE ", "DELETE "))
        for call in tx.run.call_args_list
    )
    llm_client.generate.assert_called_once()


def test_generate_summary_treats_empty_llm_text_as_unavailable(monkeypatch):
    workspace = CaseWorkspace()
    tx = _snapshot_transaction(include_items=False)
    _patch_summary_dependencies(
        monkeypatch, workspace, tx, LLMResultOk(text="  "), []
    )

    result = workspace.generate_summary("case-1")

    assert isinstance(result, CaseSummaryUnavailable)
    assert result.status == "llm_unavailable"
    assert "no summary" in result.message.lower()


def test_generate_summary_maps_unexpected_llm_exception_to_unavailable(monkeypatch):
    workspace = CaseWorkspace()
    tx = _snapshot_transaction(include_items=False)
    monkeypatch.setattr(workspace, "_execute_read", lambda callback: callback(tx))
    llm_client = MagicMock()
    llm_client.generate.side_effect = RuntimeError("provider setup failed")
    monkeypatch.setattr("app.cases.workspace.get_llm_client", lambda: llm_client)

    result = workspace.generate_summary("case-1")

    assert isinstance(result, CaseSummaryUnavailable)
    assert result.status == "llm_unavailable"
    assert result.message


def test_generate_summary_rejects_case_item_without_resolved_evidence(monkeypatch):
    workspace = CaseWorkspace()
    tx = _snapshot_transaction()
    resolver, llm_client = _patch_summary_dependencies(
        monkeypatch,
        workspace,
        tx,
        LLMResultOk(text="Must not be used."),
        [[_evidence()], []],
    )

    with pytest.raises(RuntimeError, match="No evidence is resolvable"):
        workspace.generate_summary("case-1")

    assert resolver.call_count == 2
    llm_client.generate.assert_not_called()


def test_generate_summary_rejects_cross_dataset_case_items(monkeypatch):
    workspace = CaseWorkspace()
    tx = _snapshot_transaction(entity_dataset="live_public")
    _, llm_client = _patch_summary_dependencies(
        monkeypatch,
        workspace,
        tx,
        LLMResultOk(text="Must not be used."),
        [],
    )

    with pytest.raises(DatasetIsolationViolationError):
        workspace.generate_summary("case-1")

    llm_client.generate.assert_not_called()


def test_generate_summary_reports_missing_case(monkeypatch):
    workspace = CaseWorkspace()
    tx = MagicMock()
    tx.run.return_value = _Result(record=None)
    monkeypatch.setattr(workspace, "_execute_read", lambda callback: callback(tx))
    llm_client = MagicMock()
    monkeypatch.setattr(
        "app.cases.workspace.get_llm_client", lambda: llm_client
    )

    with pytest.raises(NotFoundError, match="Case 'missing' not found"):
        workspace.generate_summary("missing")

    llm_client.generate.assert_not_called()


def test_generate_summary_rejects_mismatched_relationship_evidence_ids(monkeypatch):
    workspace = CaseWorkspace()
    tx = _snapshot_transaction()
    evidence = _evidence("different-evidence")
    _, llm_client = _patch_summary_dependencies(
        monkeypatch,
        workspace,
        tx,
        LLMResultOk(text="Must not be used."),
        [[_evidence()], [evidence]],
    )

    with pytest.raises(RuntimeError, match="references do not match"):
        workspace.generate_summary("case-1")

    llm_client.generate.assert_not_called()
