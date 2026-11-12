from contextlib import contextmanager
from unittest.mock import MagicMock

import pytest
from neo4j.exceptions import ServiceUnavailable

from app.contracts.errors import DatasetIsolationViolationError, NotFoundError
from app.contracts.evidence import Evidence
from app.evidence.resolver import EvidenceResolver


class _Result:
    def __init__(self, records):
        self.records = records

    def data(self):
        return self.records


def _patch_case_links(monkeypatch, records):
    session = MagicMock()
    session.run.return_value = _Result(records)

    @contextmanager
    def get_session():
        yield session

    monkeypatch.setattr("app.evidence.resolver.get_session", get_session)
    return session


def _evidence(evidence_id="evidence-1", dataset="synthetic_demo"):
    return Evidence(
        evidence_id=evidence_id,
        dataset=dataset,
        source_id="source-1",
        source_type="FIR",
        ingested_at="2024-01-01T00:00:00Z",
    )


def _case_link(
    evidence_id="evidence-1",
    case_dataset="synthetic_demo",
    evidence_dataset="synthetic_demo",
):
    return {
        "case_dataset": case_dataset,
        "evidence_id": evidence_id,
        "evidence_dataset": evidence_dataset,
    }


def test_for_case_resolves_each_linked_evidence_with_existing_item_resolver(
    monkeypatch,
):
    _patch_case_links(monkeypatch, [_case_link()])
    resolver = EvidenceResolver()
    evidence = _evidence()
    resolve_item = MagicMock(return_value=[evidence])
    monkeypatch.setattr(resolver, "for_case_item", resolve_item)

    result = resolver.for_case("case-1")

    assert result == [evidence]
    resolve_item.assert_called_once_with("case-1", "evidence", "evidence-1")


def test_for_case_fails_if_linked_evidence_cannot_be_resolved(monkeypatch):
    _patch_case_links(monkeypatch, [_case_link()])
    resolver = EvidenceResolver()
    resolve_item = MagicMock(return_value=[])
    monkeypatch.setattr(resolver, "for_case_item", resolve_item)

    with pytest.raises(RuntimeError, match="could not be resolved"):
        resolver.for_case("case-1")


def test_for_case_rejects_cross_dataset_link_before_resolving(monkeypatch):
    _patch_case_links(
        monkeypatch,
        [_case_link(case_dataset="synthetic_demo", evidence_dataset="live_public")],
    )
    resolver = EvidenceResolver()
    resolve_item = MagicMock()
    monkeypatch.setattr(resolver, "for_case_item", resolve_item)

    with pytest.raises(DatasetIsolationViolationError):
        resolver.for_case("case-1")

    resolve_item.assert_not_called()


def test_for_case_rechecks_dataset_on_resolved_evidence(monkeypatch):
    _patch_case_links(monkeypatch, [_case_link()])
    resolver = EvidenceResolver()
    monkeypatch.setattr(
        resolver,
        "for_case_item",
        MagicMock(return_value=[_evidence(dataset="live_public")]),
    )

    with pytest.raises(DatasetIsolationViolationError):
        resolver.for_case("case-1")


def test_for_case_returns_empty_for_case_without_direct_evidence(monkeypatch):
    _patch_case_links(
        monkeypatch,
        [
            {
                "case_dataset": "synthetic_demo",
                "evidence_id": None,
                "evidence_dataset": None,
            }
        ],
    )
    resolver = EvidenceResolver()
    resolve_item = MagicMock()
    monkeypatch.setattr(resolver, "for_case_item", resolve_item)

    assert resolver.for_case("case-1") == []
    resolve_item.assert_not_called()


def test_for_case_reports_missing_case(monkeypatch):
    _patch_case_links(monkeypatch, [])

    with pytest.raises(NotFoundError, match="Case 'missing' not found"):
        EvidenceResolver().for_case("missing")


def test_for_case_propagates_item_resolver_failure(monkeypatch):
    _patch_case_links(monkeypatch, [_case_link()])
    resolver = EvidenceResolver()
    resolve_item = MagicMock(side_effect=ServiceUnavailable("resolver unavailable"))
    monkeypatch.setattr(resolver, "for_case_item", resolve_item)

    with pytest.raises(ServiceUnavailable, match="resolver unavailable"):
        resolver.for_case("case-1")
