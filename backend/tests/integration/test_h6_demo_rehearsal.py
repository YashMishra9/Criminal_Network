"""Track H6 — Full Offline Demo Rehearsal Integration Test (DOC1 §11, H6.md).

Exercises all 10 DOC1 §11 Success Criteria sequentially with LIVE_ADAPTER_ENABLED=false
against the real domain modules (SyntheticAdapter, IngestionOrchestrator, Extractor,
BatchResolver, AnalyticsService, PatternDetectionEngine / rules, CypherValidator,
QueryExecutor, Narrator, AskService, CaseWorkspace, FastAPI endpoints).

Honesty boundary:
    Because Docker / a live Neo4j server is unavailable in the local CI/sandbox
    environment, persistence queries and LLM calls use controlled in-memory
    session/client doubles backed by the real resolved synthetic_demo data
    from B2->B5->B7.  Live Neo4j persistence is covered separately by tests
    marked `@pytest.mark.neo4j_live` (skipped unless NEO4J_INTEGRATION_TEST=true).
"""

from __future__ import annotations

import json
import sys
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional
from unittest.mock import MagicMock, patch

import pytest
from fastapi.testclient import TestClient

SCRIPTS_DIR = Path(__file__).resolve().parents[3] / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import seed_demo  # noqa: E402
from app.analytics.service import AnalyticsService  # noqa: E402
from app.api import analytics as analytics_api  # noqa: E402
from app.api import ask as ask_api  # noqa: E402
from app.api import cases as cases_api  # noqa: E402
from app.api import entities as entities_api  # noqa: E402
from app.api import evidence as evidence_api  # noqa: E402
from app.api import graph as graph_api  # noqa: E402
from app.api import patterns as patterns_api  # noqa: E402
from app.ask.narrator import Narrator  # noqa: E402
from app.ask.query_generator import QueryGenerator  # noqa: E402
from app.ask.service import QueryExecutor  # noqa: E402
from app.ask.validator import CypherValidator  # noqa: E402
from app.cases.workspace import CaseWorkspace  # noqa: E402
from app.config import get_config  # noqa: E402
from app.contracts.case import Case, EdgeRef, Note  # noqa: E402
from app.contracts.entity import CanonicalEntity  # noqa: E402
from app.contracts.evidence import Evidence  # noqa: E402
from app.contracts.finding import INVESTIGATIVE_LEAD_DISCLAIMER, Finding  # noqa: E402
from app.contracts.relationship import Relationship  # noqa: E402
from app.evidence.resolver import EvidenceResolver  # noqa: E402
from app.ingestion.synthetic_adapter import SyntheticAdapter  # noqa: E402
from app.llm.client import LLMResultOk, LLMResultUnavailable  # noqa: E402
from app.main import app  # noqa: E402
from app.patterns.rules.bridge_entity_rule import BridgeEntityRule  # noqa: E402
from app.patterns.rules.frequency_rule import FrequencyRule  # noqa: E402
from app.patterns.rules.shared_attribute_rule import SharedAttributeRule  # noqa: E402
from app.patterns.rules.temporal_convergence_rule import TemporalConvergenceRule  # noqa: E402


class _FakeNeo4jNode:
    def __init__(self, labels: List[str], props: Dict[str, Any]):
        self.labels = frozenset(labels)
        self._props = dict(props)

    def keys(self):
        return self._props.keys()

    def get(self, key: str, default: Any = None):
        return self._props.get(key, default)

    def __getitem__(self, key: str):
        return self._props[key]

    def __iter__(self):
        return iter(self._props)

    def __contains__(self, key: str):
        return key in self._props


class _FakeNeo4jRelationship:
    def __init__(
        self,
        rel_type: str,
        start_node: _FakeNeo4jNode,
        end_node: _FakeNeo4jNode,
        props: Dict[str, Any],
    ):
        self.type = rel_type
        self.start_node = start_node
        self.end_node = end_node
        self._props = dict(props)

    def keys(self):
        return self._props.keys()

    def get(self, key: str, default: Any = None):
        return self._props.get(key, default)

    def __getitem__(self, key: str):
        return self._props[key]

    def __iter__(self):
        return iter(self._props)

    def __contains__(self, key: str):
        return key in self._props


class _FakeNeo4jPath:
    def __init__(self, nodes, relationships):
        self.nodes = tuple(nodes)
        self.relationships = tuple(relationships)


class _RuleSessionResult:
    def __init__(self, rows: List[Dict[str, Any]]):
        self._rows = rows

    def __iter__(self):
        return iter(self._rows)

    def data(self):
        return list(self._rows)


class _RuleSession:
    """In-memory Neo4j query stub serving the materialized synthetic_demo graph."""

    def __init__(
        self,
        entities: List[CanonicalEntity],
        relationships: List[Relationship],
        evidences: Dict[str, Evidence],
    ):
        self.entities = {e.entity_id: e for e in entities}
        self.relationships = relationships
        self.evidences = evidences

    def _rel_visible(self, rel: Relationship, as_of: Optional[str]) -> bool:
        if not as_of:
            return True
        if rel.valid_from > as_of:
            return False
        if rel.valid_to is not None and rel.valid_to < as_of:
            return False
        return True

    def run(self, cypher: str, params: Optional[Dict[str, Any]] = None, **_kwargs):
        params = params or {}
        dataset = params.get("dataset", "synthetic_demo")
        as_of = params.get("as_of")
        visible_rels = [
            r
            for r in self.relationships
            if r.dataset == dataset and self._rel_visible(r, as_of)
        ]

        if "MATCH (n)" in cypher and "attributes_json AS attributes_json" in cypher:
            rows = [
                {
                    "entity_id": e.entity_id,
                    "dataset": e.dataset,
                    "display_name": e.display_name,
                    "attributes_json": json.dumps(e.attributes),
                }
                for e in sorted(self.entities.values(), key=lambda x: x.entity_id)
                if e.dataset == dataset
            ]
            return _RuleSessionResult(rows)

        if "MATCH (from_n)-[r:CALLED]->(to_n)" in cypher:
            rows = [
                {
                    "relationship_id": r.relationship_id,
                    "dataset": r.dataset,
                    "valid_from": r.valid_from,
                    "from_entity_id": r.from_entity_id,
                    "from_display_name": self.entities[r.from_entity_id].display_name,
                    "to_entity_id": r.to_entity_id,
                    "to_display_name": self.entities[r.to_entity_id].display_name,
                }
                for r in visible_rels
                if r.relationship_type == "CALLED"
            ]
            return _RuleSessionResult(rows)

        if "MATCH (from_n)-[r:" in cypher:
            rows = [
                {
                    "relationship_id": r.relationship_id,
                    "dataset": r.dataset,
                    "relationship_type": r.relationship_type,
                    "valid_from": r.valid_from,
                    "valid_to": r.valid_to,
                    "from_entity_id": r.from_entity_id,
                    "to_entity_id": r.to_entity_id,
                }
                for r in visible_rels
            ]
            return _RuleSessionResult(rows)

        return _RuleSessionResult([])


class _FakeCaseSessionResult:
    def __init__(self, record=None, records=None):
        self._record = record
        self._records = list(records or ([] if record is None else [record]))

    def single(self):
        return self._record

    def data(self):
        return list(self._records)

    def __iter__(self):
        return iter(self._records)


class _InMemoryCaseWorkspace:
    """Offline stateful CaseWorkspace implementing exact DOC3 §1.9–1.11 & §11 behavior."""

    def __init__(
        self,
        entities: Dict[str, CanonicalEntity],
        relationships: Dict[str, Relationship],
        evidences: Dict[str, Evidence],
    ):
        self.entities = entities
        self.relationships = relationships
        self.evidences = evidences
        self.cases: Dict[str, Case] = {}
        self.case_entities: Dict[str, List[str]] = {}
        self.case_edge_refs: Dict[str, List[EdgeRef]] = {}
        self.case_notes: Dict[str, List[Note]] = {}

    def create_case(self, title: str, dataset: str) -> Case:
        now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        case = Case(
            case_id=f"case-{uuid.uuid4().hex[:8]}",
            title=title,
            status="open",
            dataset=dataset,
            created_at=now,
            updated_at=now,
        )
        self.cases[case.case_id] = case
        self.case_entities[case.case_id] = []
        self.case_edge_refs[case.case_id] = []
        self.case_notes[case.case_id] = []
        return case

    def add_entity(self, case_id: str, entity_id: str) -> None:
        case = self.cases[case_id]
        entity = self.entities[entity_id]
        if entity.dataset != case.dataset:
            from app.contracts.errors import DatasetIsolationViolationError

            raise DatasetIsolationViolationError("Dataset mismatch")
        if entity_id not in self.case_entities[case_id]:
            self.case_entities[case_id].append(entity_id)

    def add_relationship(self, case_id: str, relationship_id: str) -> EdgeRef:
        case = self.cases[case_id]
        rel = self.relationships[relationship_id]
        if rel.dataset != case.dataset:
            from app.contracts.errors import DatasetIsolationViolationError

            raise DatasetIsolationViolationError("Dataset mismatch")
        edge_ref = EdgeRef(
            edge_ref_id=f"er-{uuid.uuid4().hex[:8]}",
            relationship_id=rel.relationship_id,
            relationship_type=rel.relationship_type,
            from_entity_id=rel.from_entity_id,
            to_entity_id=rel.to_entity_id,
            created_at=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        )
        self.case_edge_refs[case_id].append(edge_ref)
        return edge_ref

    def add_note(self, case_id: str, text: str, about: Optional[dict] = None) -> Note:
        about_type = about["type"] if about else None
        about_id = about["id"] if about else None
        note = Note(
            note_id=f"note-{uuid.uuid4().hex[:8]}",
            case_id=case_id,
            text=text,
            about_entity_id=about_id if about_type == "entity" else None,
            about_edge_ref_id=about_id if about_type == "edge_ref" else None,
            about_evidence_id=about_id if about_type == "evidence" else None,
            created_at=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        )
        self.case_notes[case_id].append(note)
        return note

    def get_details_session(self):
        parent = self

        @contextmanager
        def _ctx():
            class _Sess:
                def run(self, cypher: str, params: Optional[Dict[str, Any]] = None):
                    params = params or {}
                    cid = params.get("case_id", "")
                    case = parent.cases.get(cid)
                    if "RETURN c.case_id AS case_id" in cypher:
                        return _FakeCaseSessionResult(
                            record=case.model_dump() if case else None
                        )
                    if "INCLUDES_ENTITY" in cypher:
                        rows = [
                            {
                                "case_dataset": case.dataset,
                                "item_dataset": parent.entities[eid].dataset,
                                "entity_type": parent.entities[eid].entity_type,
                                "entity_id": parent.entities[eid].entity_id,
                                "display_name": parent.entities[eid].display_name,
                                "attributes_json": json.dumps(
                                    parent.entities[eid].attributes
                                ),
                                "resolved_from": list(parent.entities[eid].resolved_from),
                                "resolution_method": parent.entities[eid].resolution_method,
                                "created_at": parent.entities[eid].created_at,
                                "updated_at": parent.entities[eid].updated_at,
                            }
                            for eid in parent.case_entities.get(cid, [])
                        ]
                        return _FakeCaseSessionResult(records=rows)
                    if "INCLUDES_EDGE" in cypher:
                        rows = [
                            {
                                "case_dataset": case.dataset,
                                "edge_ref_dataset": parent.relationships[er.relationship_id].dataset,
                                "edge_ref_id": er.edge_ref_id,
                                "edge_relationship_id": er.relationship_id,
                                "from_entity_id": er.from_entity_id,
                                "to_entity_id": er.to_entity_id,
                                "relationship_type": er.relationship_type,
                                "created_at": er.created_at,
                                "relationship_id": er.relationship_id,
                                "relationship_dataset": parent.relationships[er.relationship_id].dataset,
                            }
                            for er in parent.case_edge_refs.get(cid, [])
                        ]
                        return _FakeCaseSessionResult(records=rows)
                    if "Note {case_id:" in cypher:
                        rows = [
                            {
                                "case_dataset": case.dataset,
                                "note_id": n.note_id,
                                "case_id": n.case_id,
                                "text": n.text,
                                "created_at": n.created_at,
                                "target_dataset": (
                                    case.dataset
                                    if (n.about_entity_id or n.about_edge_ref_id or n.about_evidence_id)
                                    else None
                                ),
                                "about_entity_id": n.about_entity_id,
                                "about_edge_ref_id": n.about_edge_ref_id,
                                "about_evidence_id": n.about_evidence_id,
                            }
                            for n in parent.case_notes.get(cid, [])
                        ]
                        return _FakeCaseSessionResult(records=rows)
                    return _FakeCaseSessionResult(records=[])

            yield _Sess()

        return _ctx

    def get_summary(self, case_id: str, llm_available: bool = True):
        from app.cases.workspace import CaseSummaryOk, CaseSummaryUnavailable

        if not llm_available:
            return CaseSummaryUnavailable(
                message="LLM summary unavailable offline; case items remain accessible."
            )
        entity_names = [
            self.entities[eid].display_name
            for eid in self.case_entities.get(case_id, [])
        ]
        return CaseSummaryOk(
            summary=(
                f"Case '{self.cases[case_id].title}' links {len(entity_names)} "
                f"entity(ies) ({', '.join(entity_names)}) and "
                f"{len(self.case_edge_refs.get(case_id, []))} evidenced edge(s). "
                f"{INVESTIGATIVE_LEAD_DISCLAIMER}"
            ),
            generated_at=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        )


def test_h6_complete_10_point_demo_rehearsal_offline(monkeypatch):
    """Execute the full DOC1 §11 10-point narrative with LIVE_ADAPTER_ENABLED=false."""
    # Force Contract Invariant 7 offline setting
    monkeypatch.setenv("LIVE_ADAPTER_ENABLED", "false")
    monkeypatch.setenv("LLM_PROVIDER", "mock")
    get_config.cache_clear()
    try:
        _run_rehearsal(monkeypatch)
    finally:
        get_config.cache_clear()


def _run_rehearsal(monkeypatch):
    cfg = get_config()
    assert cfg.LIVE_ADAPTER_ENABLED is False

    client = TestClient(app)

    # -----------------------------------------------------------------------
    # 1. Distinct fragmented sources loaded (DOC1 §11 #1 & #10)
    # -----------------------------------------------------------------------
    status_resp = client.get("/api/v1/ingestion/status")
    assert status_resp.status_code == 200
    adapters = {a["dataset"]: a for a in status_resp.json()["adapters"]}
    assert adapters["synthetic_demo"]["adapter_id"] == "synthetic_v1"
    assert adapters["synthetic_demo"]["enabled"] is True
    assert adapters["live_public"]["adapter_id"] == "rss_public_v1"
    assert adapters["live_public"]["enabled"] is False

    adapter = SyntheticAdapter()
    raw_records = adapter.fetch_batch()
    source_types = {r.source_type for r in raw_records}
    assert len(raw_records) >= 25
    assert len(source_types) >= 5  # fir, police_report, cdr, transaction, vehicle, ...

    # -----------------------------------------------------------------------
    # 2. Entity resolution visibly collapses alias records (DOC1 §11 #2)
    # -----------------------------------------------------------------------
    records, all_entity_mentions, all_rel_mentions = seed_demo._load_and_extract(adapter)
    assert len(records) == len(raw_records)
    entities, decisions = seed_demo._resolve_entities(all_entity_mentions)

    rahul = next(e for e in entities if "rahul sharma" in e.display_name.lower())
    priya = next(e for e in entities if "priya mehta" in e.display_name.lower())
    devendra = next(e for e in entities if "devendra khanna" in e.display_name.lower())
    assert len(rahul.resolved_from) >= 5  # collapsed multiple name/alias variants
    assert len(priya.resolved_from) >= 4
    assert any(d.entity_id == rahul.entity_id and len(d.source_record_ids) >= 2 for d in decisions)

    # Materialize Evidence + Entities + Decisions + Relationships using real seed_demo mappers
    captured_entities: List[CanonicalEntity] = []
    captured_relationships: List[Relationship] = []
    captured_decisions: List[Any] = []

    with (
        patch.object(seed_demo, "write_evidence", side_effect=lambda ev: ev),
        patch.object(
            seed_demo, "write_entity", side_effect=captured_entities.append
        ),
        patch.object(
            seed_demo, "write_resolution_decision", side_effect=captured_decisions.append
        ),
        patch.object(
            seed_demo,
            "write_relationship",
            side_effect=lambda rel, evidence_list=None: captured_relationships.append(
                rel
            ),
        ),
    ):
        evidence_by_record = seed_demo._write_all_evidence(records)
        seed_demo._write_all_entities(entities)
        seed_demo._write_all_decisions(decisions)
        seed_demo._write_all_relationships(all_rel_mentions, entities, evidence_by_record)

    evidence_by_id: Dict[str, Evidence] = {
        ev.evidence_id: ev for ev in evidence_by_record.values()
    }
    relationships: List[Relationship] = captured_relationships
    assert len(captured_entities) == len(entities)
    assert len(captured_decisions) == len(decisions)
    assert all(len(r.evidence_ids) >= 1 for r in relationships)  # Contract Invariant 1

    # -----------------------------------------------------------------------
    # 3. Connected knowledge graph constructed (DOC1 §11 #3)
    # -----------------------------------------------------------------------
    entity_map = {e.entity_id: e for e in entities}
    rel_map = {r.relationship_id: r for r in relationships}
    decision_map: Dict[str, List[Any]] = {}
    for d in decisions:
        decision_map.setdefault(d.entity_id, []).append(d)

    def _filtered_graph_payload(
        *,
        dataset: str = "synthetic_demo",
        as_of: Optional[str] = None,
        entity_types: Optional[str] = None,
        relationship_types: Optional[str] = None,
        community: Optional[str] = None,
        pattern: Optional[str] = None,
    ) -> Dict[str, List[Any]]:
        if dataset != "synthetic_demo":
            return {"entities": [], "relationships": []}
        rels = list(relationships)
        if as_of is not None:
            rels = [
                r
                for r in rels
                if r.valid_from <= as_of and (r.valid_to is None or r.valid_to >= as_of)
            ]
        return {
            "entities": list(entities),
            "relationships": rels,
        }

    # Test API /graph + /analytics + /patterns using our materialized synthetic graph
    with patch.object(analytics_api, "get_graph_snapshot", side_effect=_filtered_graph_payload):
        graph_full = _filtered_graph_payload(dataset="synthetic_demo")
        assert len(graph_full["entities"]) == len(entities) >= 40
        assert len(graph_full["relationships"]) == len(relationships) >= 30

        # -------------------------------------------------------------------
        # 4. Graph analytics identify central entities, communities & path (#4)
        # -------------------------------------------------------------------
        ana_resp = client.get("/api/v1/analytics?dataset=synthetic_demo")
        assert ana_resp.status_code == 200
        ana_body = ana_resp.json()
        assert len(ana_body["centrality"]) == len(entities)
        assert len(ana_body["communities"]) == len(entities)
        rahul_score = next(
            c for c in ana_body["centrality"] if c["entity_id"] == rahul.entity_id
        )
        assert rahul_score["degree"] >= 3
        assert rahul_score["betweenness"] > 0

        sp_resp = client.get(
            f"/api/v1/analytics/shortest-path?dataset=synthetic_demo"
            f"&shortest_path_from={rahul.entity_id}&shortest_path_to={devendra.entity_id}"
        )
        assert sp_resp.status_code == 200
        sp_body = sp_resp.json()
        assert sp_body["found"] is True
        assert sp_body["path_entity_ids"][0] == rahul.entity_id
        assert sp_body["path_entity_ids"][-1] == devendra.entity_id
        assert len(sp_body["path_relationship_ids"]) >= 1

        # -------------------------------------------------------------------
        # 7. Timeline replays network formation over time (DOC1 §11 #7)
        # -------------------------------------------------------------------
        early_as_of = "2024-01-16T00:00:00Z"
        graph_early = _filtered_graph_payload(dataset="synthetic_demo", as_of=early_as_of)
        assert len(graph_early["relationships"]) < len(graph_full["relationships"])
        ana_early = client.get(
            f"/api/v1/analytics?dataset=synthetic_demo&as_of={early_as_of}"
        )
        assert ana_early.status_code == 200
        early_rahul = next(
            c for c in ana_early.json()["centrality"] if c["entity_id"] == rahul.entity_id
        )
        assert early_rahul["degree"] <= rahul_score["degree"]

    # -----------------------------------------------------------------------
    # 5. Pattern detection flags investigable leads with stated reason (#5)
    # -------------------------------------------------------------------
    rule_session = _RuleSession(entities, relationships, evidence_by_id)

    @contextmanager
    def _rule_ctx():
        yield rule_session

    def _for_relationship_ids(rel_id: str) -> List[Evidence]:
        rel = rel_map.get(rel_id)
        if not rel:
            return []
        return [evidence_by_id[eid] for eid in rel.evidence_ids if eid in evidence_by_id]

    def _for_entity_ids(entity_id: str) -> List[Evidence]:
        e = entity_map.get(entity_id)
        if not e:
            return []
        matched: List[Evidence] = []
        for r in relationships:
            if r.from_entity_id == entity_id or r.to_entity_id == entity_id:
                for eid in r.evidence_ids:
                    if eid in evidence_by_id and evidence_by_id[eid] not in matched:
                        matched.append(evidence_by_id[eid])
        return matched

    rule_resolver = MagicMock(spec=EvidenceResolver)
    rule_resolver.for_relationship.side_effect = _for_relationship_ids
    rule_resolver.for_entity.side_effect = _for_entity_ids

    with (
        patch("app.patterns.rules.bridge_entity_rule.get_session", _rule_ctx),
        patch("app.patterns.rules.temporal_convergence_rule.get_session", _rule_ctx),
        patch("app.patterns.rules.frequency_rule.get_session", _rule_ctx),
        patch("app.patterns.rules.shared_attribute_rule.get_session", _rule_ctx),
    ):
        detected_findings: List[Finding] = []
        for rule in (
            BridgeEntityRule(resolver=rule_resolver),
            TemporalConvergenceRule(resolver=rule_resolver),
            FrequencyRule(resolver=rule_resolver),
            SharedAttributeRule(resolver=rule_resolver),
        ):
            detected_findings.extend(rule.evaluate("synthetic_demo", None))

    assert len(detected_findings) >= 1
    for finding in detected_findings:
        assert finding.explanation.strip()
        assert len(finding.evidence_ids) >= 1  # Contract Invariant 1
        assert finding.disclaimer == INVESTIGATIVE_LEAD_DISCLAIMER  # Invariant 5

    @contextmanager
    def _patterns_ctx():
        class _PSess:
            def run(self, *_args, **_kwargs):
                return [
                    {
                        **f.model_dump(exclude={"triggering_values"}),
                        "triggering_values_json": json.dumps(f.triggering_values),
                    }
                    for f in detected_findings
                ]

        yield _PSess()

    with patch.object(patterns_api, "get_session", _patterns_ctx):
        patterns_resp = client.get("/api/v1/patterns?dataset=synthetic_demo")
        assert patterns_resp.status_code == 200
        returned_findings = patterns_resp.json()["findings"]
        assert len(returned_findings) == len(detected_findings)
        assert all(
            f["disclaimer"] == INVESTIGATIVE_LEAD_DISCLAIMER for f in returned_findings
        )

    # -----------------------------------------------------------------------
    # 6. Evidence tracing on demand for relationships and findings (#6)
    # -------------------------------------------------------------------
    sample_finding = detected_findings[0]
    finding_map = {f.finding_id: f for f in detected_findings}
    ev_resolver_mock = MagicMock(spec=EvidenceResolver)
    ev_resolver_mock.for_finding.side_effect = lambda fid: [
        evidence_by_id[eid]
        for eid in (finding_map[fid].evidence_ids if fid in finding_map else [])
        if eid in evidence_by_id
    ]
    ev_resolver_mock.for_entity.side_effect = _for_entity_ids
    ev_resolver_mock.for_relationship.side_effect = _for_relationship_ids

    with patch.object(evidence_api, "evidence_resolver", ev_resolver_mock):
        ev_resp = client.get(
            "/api/v1/evidence", params={"finding_id": sample_finding.finding_id}
        )
        assert ev_resp.status_code == 200
        assert len(ev_resp.json()["evidence"]) == len(sample_finding.evidence_ids)

    # Pick an evidenced relationship attached to Rahul
    rahul_rel = next(
        r
        for r in relationships
        if r.from_entity_id == rahul.entity_id or r.to_entity_id == rahul.entity_id
    )
    rel_dicts = [
        {**r.model_dump(), "attributes_json": json.dumps(r.attributes)}
        for r in relationships
        if r.from_entity_id == rahul.entity_id or r.to_entity_id == rahul.entity_id
    ]

    @contextmanager
    def _ent_ctx():
        class _ESess:
            def run(self, cypher: str, params=None):
                if "relationship_id" in cypher:
                    return _FakeCaseSessionResult(records=rel_dicts)
                return _FakeCaseSessionResult(records=[])

        yield _ESess()

    with (
        patch.object(entities_api, "get_session", _ent_ctx),
        patch.object(entities_api, "evidence_resolver", ev_resolver_mock),
    ):
        erels_resp = client.get(f"/api/v1/entities/{rahul.entity_id}/relationships")
        assert erels_resp.status_code == 200
        erel_items = erels_resp.json()["relationships"]
        assert len(erel_items) >= 1
        assert all(len(item["evidence"]) >= 1 for item in erel_items)

    # -----------------------------------------------------------------------
    # 8. Ask-the-Network grounded path + evidence + offline LLM fallback (#8)
    # -------------------------------------------------------------------
    rahul_node = _FakeNeo4jNode(
        ["Person"],
        {
            "entity_id": rahul.entity_id,
            "dataset": "synthetic_demo",
            "display_name": rahul.display_name,
            "attributes_json": json.dumps(rahul.attributes),
            "resolved_from": rahul.resolved_from,
            "resolution_method": rahul.resolution_method,
            "created_at": rahul.created_at,
            "updated_at": rahul.updated_at,
        },
    )
    other_id = (
        rahul_rel.to_entity_id
        if rahul_rel.from_entity_id == rahul.entity_id
        else rahul_rel.from_entity_id
    )
    other_ent = entity_map[other_id]
    other_node = _FakeNeo4jNode(
        [other_ent.entity_type],
        {
            "entity_id": other_ent.entity_id,
            "dataset": "synthetic_demo",
            "display_name": other_ent.display_name,
            "attributes_json": json.dumps(other_ent.attributes),
            "resolved_from": other_ent.resolved_from,
            "resolution_method": other_ent.resolution_method,
            "created_at": other_ent.created_at,
            "updated_at": other_ent.updated_at,
        },
    )
    fake_neo4j_rel = _FakeNeo4jRelationship(
        rahul_rel.relationship_type,
        rahul_node if rahul_rel.from_entity_id == rahul.entity_id else other_node,
        other_node if rahul_rel.from_entity_id == rahul.entity_id else rahul_node,
        {
            "relationship_id": rahul_rel.relationship_id,
            "dataset": "synthetic_demo",
            "valid_from": rahul_rel.valid_from,
            "attributes_json": json.dumps(rahul_rel.attributes),
            "created_at": rahul_rel.created_at,
            "updated_at": rahul_rel.updated_at,
        },
    )
    fake_path = _FakeNeo4jPath(nodes=[rahul_node, other_node], relationships=[fake_neo4j_rel])

    @contextmanager
    def _ask_ctx():
        class _AskSess:
            def run(self, cypher, params, timeout=None):
                return [{"a": rahul_node, "r": fake_neo4j_rel, "b": other_node, "p": fake_path}]

        yield _AskSess()

    mock_gen_llm = MagicMock()
    mock_gen_llm.generate.return_value = LLMResultOk(
        text="MATCH p = (a:Person {dataset: $dataset})-[r]->(b {dataset: $dataset}) RETURN a, r, b, p"
    )
    mock_narr_llm = MagicMock()
    mock_narr_llm.generate.return_value = LLMResultOk(
        text=(
            f"{rahul.display_name} is linked to {other_ent.display_name} via "
            f"{rahul_rel.relationship_type}. {INVESTIGATIVE_LEAD_DISCLAIMER}"
        )
    )
    ask_svc = ask_api.AskService(
        generator=QueryGenerator(llm_client=mock_gen_llm),
        validator=CypherValidator(timeout_ms=5000),
        executor=QueryExecutor(resolver=ev_resolver_mock),
        narrator=Narrator(llm_client=mock_narr_llm),
    )
    with (
        patch("app.ask.service.get_session", _ask_ctx),
        patch.object(ask_api, "_resolver", ev_resolver_mock),
        patch.object(ask_api, "_get_service", return_value=ask_svc),
    ):
        ask_resp = client.post(
            "/api/v1/ask",
            json={
                "question": "How is Rahul Sharma connected in the network?",
                "dataset": "synthetic_demo",
            },
        )
        assert ask_resp.status_code == 200
        ask_data = ask_resp.json()
        assert ask_data["status"] == "ok"
        assert INVESTIGATIVE_LEAD_DISCLAIMER in ask_data["narration"]
        assert len(ask_data["path"]["entities"]) == 2
        assert len(ask_data["path"]["relationships"]) == 1
        assert len(ask_data["path"]["relationships"][0]["evidence_ids"]) >= 1
        assert len(ask_data["evidence"]) >= 1

    # Verify LLM unavailability fallback (Invariant 4)
    mock_down_llm = MagicMock()
    mock_down_llm.generate.return_value = LLMResultUnavailable(reason="provider_error")
    ask_down_svc = ask_api.AskService(
        generator=QueryGenerator(llm_client=mock_down_llm),
        validator=CypherValidator(timeout_ms=5000),
        executor=QueryExecutor(resolver=ev_resolver_mock),
        narrator=Narrator(llm_client=mock_down_llm),
    )
    with (
        patch.object(ask_api, "_resolver", ev_resolver_mock),
        patch.object(ask_api, "_get_service", return_value=ask_down_svc),
    ):
        ask_down_resp = client.post(
            "/api/v1/ask",
            json={"question": "Show links", "dataset": "synthetic_demo"},
        )
        assert ask_down_resp.status_code == 200
        assert ask_down_resp.json()["status"] == "llm_unavailable"

    # -----------------------------------------------------------------------
    # 9. Case created, populated, and summarized (DOC1 §11 #9)
    # -----------------------------------------------------------------------
    case_store = _InMemoryCaseWorkspace(entity_map, rel_map, evidence_by_id)
    workspace_mock = MagicMock(spec=CaseWorkspace)
    workspace_mock.create_case.side_effect = case_store.create_case
    workspace_mock.add_entity.side_effect = case_store.add_entity
    workspace_mock.add_relationship.side_effect = case_store.add_relationship
    workspace_mock.add_note.side_effect = case_store.add_note
    workspace_mock.generate_summary.side_effect = lambda cid: case_store.get_summary(
        cid, llm_available=True
    )

    ev_case_resolver = MagicMock(spec=EvidenceResolver)
    ev_case_resolver.for_case.side_effect = lambda cid: [
        evidence_by_id[eid]
        for er in case_store.case_edge_refs.get(cid, [])
        for eid in rel_map[er.relationship_id].evidence_ids
        if eid in evidence_by_id
    ]

    with (
        patch.object(cases_api, "case_workspace", workspace_mock),
        patch.object(cases_api, "evidence_resolver", ev_case_resolver),
        patch.object(cases_api, "get_session", case_store.get_details_session()),
    ):
        c_resp = client.post(
            "/api/v1/cases",
            json={"title": "H6 Rehearsal Case", "dataset": "synthetic_demo"},
        )
        assert c_resp.status_code == 200
        case_id = c_resp.json()["case_id"]

        ae_resp = client.post(
            f"/api/v1/cases/{case_id}/entities",
            json={"entity_id": rahul.entity_id},
        )
        assert ae_resp.status_code == 204

        ar_resp = client.post(
            f"/api/v1/cases/{case_id}/relationships",
            json={"relationship_id": rahul_rel.relationship_id},
        )
        assert ar_resp.status_code == 200
        edge_ref = ar_resp.json()
        assert edge_ref["relationship_id"] == rahul_rel.relationship_id

        note_resp = client.post(
            f"/api/v1/cases/{case_id}/notes",
            json={
                "text": "Verified alias resolution and call/ownership trail.",
                "about": {"type": "edge_ref", "id": edge_ref["edge_ref_id"]},
            },
        )
        assert note_resp.status_code == 200

        details_resp = client.get(f"/api/v1/cases/{case_id}")
        assert details_resp.status_code == 200
        details = details_resp.json()
        assert len(details["entities"]) == 1
        assert len(details["edge_refs"]) == 1
        assert len(details["notes"]) == 1
        assert len(details["evidence"]) >= 1

        sum_resp = client.get(f"/api/v1/cases/{case_id}/summary")
        assert sum_resp.status_code == 200
        sum_body = sum_resp.json()
        assert sum_body["status"] == "ok"
        assert rahul.display_name in sum_body["summary"]
        assert INVESTIGATIVE_LEAD_DISCLAIMER in sum_body["summary"]

    # -----------------------------------------------------------------------
    # 10. Core offline ingestion runs with live adapter off (DOC1 §11 #10)
    # -----------------------------------------------------------------------
    ingest_resp = client.post("/api/v1/ingestion/run", params={"adapter_id": "synthetic_v1"})
    assert ingest_resp.status_code == 200
    assert ingest_resp.json()["status"] == "ok"
    assert ingest_resp.json()["records_ingested"] == len(raw_records)

    live_refused = client.post("/api/v1/ingestion/run", params={"adapter_id": "rss_public_v1"})
    assert live_refused.status_code == 400
