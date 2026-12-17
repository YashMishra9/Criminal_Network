"""End-to-end demo flow against a live Neo4j (DOC1 §11 success criteria).

Marked `neo4j_live`: these run the real pipeline (synthetic adapter → extraction →
resolution → graph writes → pattern detection → analytics → case workspace →
evidence) against the Neo4j instance in NEO4J_URI. Skipped when Neo4j is absent:

    pytest -m neo4j_live

The fixture wipes and reseeds only `synthetic_demo` (never `live_public`).
"""

from __future__ import annotations

import pytest

from app.analytics.service import AnalyticsService
from app.cases.workspace import CaseWorkspace
from app.contracts.analytics import AnalyticsRequest
from app.contracts.errors import DatasetIsolationViolationError
from app.evidence.resolver import evidence_resolver
from app.graph.connection import get_session, health_check
from app.graph.schema import apply_schema, entity_label_filter
from app.ingestion.pipeline import ingest_records
from app.ingestion.synthetic_adapter import SyntheticAdapter
from app.llm.client import LLMResultUnavailable

pytestmark = [
    pytest.mark.neo4j_live,
    pytest.mark.skipif(not health_check(), reason="requires a live Neo4j instance"),
]

DATASET = "synthetic_demo"


class _UnavailableLLM:
    def generate(self, prompt, context, options=None):
        return LLMResultUnavailable(reason="provider_error")


def _wipe_synthetic():
    with get_session() as session:
        session.run("MATCH (n {dataset: $dataset}) DETACH DELETE n", {"dataset": DATASET})
        session.run(
            """
            MATCH (rd:ResolutionDecision)
            WHERE NOT EXISTS { MATCH ()-[:RESOLVED_FROM]->(rd) }
            DETACH DELETE rd
            """
        )


@pytest.fixture(scope="module")
def seeded_graph():
    _wipe_synthetic()
    apply_schema()
    summary = ingest_records(SyntheticAdapter().fetch_batch(), dataset=DATASET)
    assert summary.records > 0, "the synthetic dataset produced no records"
    return summary


def _entities():
    with get_session() as session:
        return [
            dict(row)
            for row in session.run(
                """
                MATCH (n) WHERE n.dataset = $dataset AND n.entity_id IS NOT NULL
                RETURN n.entity_id AS entity_id, labels(n) AS labels,
                       n.display_name AS display_name
                ORDER BY n.entity_id
                """,
                {"dataset": DATASET},
            )
        ]


def _first_relationship():
    with get_session() as session:
        record = session.run(
            """
            MATCH (a)-[r]->(b)
            WHERE r.dataset = $dataset AND r.relationship_id IS NOT NULL
            RETURN r.relationship_id AS relationship_id
            LIMIT 1
            """,
            {"dataset": DATASET},
        ).single()
    return record["relationship_id"] if record else None


def test_pipeline_writes_an_evidence_complete_graph(seeded_graph):
    with get_session() as session:
        evidence = session.run(
            "MATCH (ev:Evidence) WHERE ev.dataset = $dataset RETURN count(ev) AS total",
            {"dataset": DATASET},
        ).single()["total"]
        relationships = session.run(
            """
            MATCH ()-[r]->()
            WHERE r.dataset = $dataset AND r.relationship_id IS NOT NULL
            RETURN count(r) AS total
            """,
            {"dataset": DATASET},
        ).single()["total"]
        edge_refs = session.run(
            "MATCH (er:EdgeRef) WHERE er.dataset = $dataset RETURN count(er) AS total",
            {"dataset": DATASET},
        ).single()["total"]

    counts = {"evidence": evidence, "relationships": relationships, "edge_refs": edge_refs}
    assert counts["evidence"] > 0
    assert counts["relationships"] > 0
    # Invariant 12: exactly one EdgeRef per relationship.
    assert counts["edge_refs"] == counts["relationships"]


def test_every_relationship_has_evidence_through_its_edge_ref(seeded_graph):
    relationship_id = _first_relationship()
    assert relationship_id is not None

    evidence = evidence_resolver.for_relationship(relationship_id)

    assert evidence, f"relationship {relationship_id} has no evidence"
    assert all(item.dataset == DATASET for item in evidence)


def test_entity_provenance_resolves_to_source_records(seeded_graph):
    entity = next(row for row in _entities() if row["labels"][0] == "Person")

    evidence = evidence_resolver.for_entity(entity["entity_id"])

    assert evidence, f"entity {entity['display_name']} has no resolvable evidence"
    assert all(item.source_id for item in evidence)


def test_alias_merging_collapses_khanna_entities(seeded_graph):
    khanna_orgs = [
        row for row in _entities() if "khanna" in (row["display_name"] or "").lower()
        and "Organization" in row["labels"]
    ]
    assert len(khanna_orgs) == 1, [row["display_name"] for row in khanna_orgs]

    with get_session() as session:
        # entity_id also exists on ResolutionDecision nodes (DOC3 §1.7), so the
        # lookup must be restricted to CanonicalEntity labels or `.single()`
        # returns an arbitrary row (and `resolved_from` is null there).
        mentions = session.run(
            f"MATCH (n) WHERE n.entity_id = $entity_id AND {entity_label_filter('n')} "
            "RETURN size(n.resolved_from) AS mentions",
            {"entity_id": khanna_orgs[0]["entity_id"]},
        ).single()
    assert mentions["mentions"] >= 2


def test_analytics_runs_over_the_seeded_graph(seeded_graph):
    with get_session() as session:
        relationships = [
            dict(row)
            for row in session.run(
                """
                MATCH (a)-[r]->(b)
                WHERE r.dataset = $dataset AND r.relationship_id IS NOT NULL
                RETURN r.relationship_id AS relationship_id, r.dataset AS dataset,
                       r.valid_from AS valid_from, r.valid_to AS valid_to,
                       a.entity_id AS from_entity_id, b.entity_id AS to_entity_id
                """,
                {"dataset": DATASET},
            )
        ]

    request = AnalyticsRequest(
        dataset=DATASET, algorithms=["degree", "betweenness", "pagerank", "community"]
    )
    result, shortest = AnalyticsService().compute(request, relationships=relationships)

    assert shortest is None
    assert result.centrality
    assert result.communities
    assert max(entry.degree for entry in result.centrality) > 0


def test_case_workspace_full_flow(seeded_graph):
    workspace = CaseWorkspace(llm_client=_UnavailableLLM())
    entity = next(row for row in _entities() if "Organization" in row["labels"])
    relationship_id = _first_relationship()

    case = workspace.create_case("Operation Falcon", DATASET)
    workspace.add_entity(case.case_id, entity["entity_id"])
    edge_ref = workspace.add_relationship(case.case_id, relationship_id)
    note = workspace.add_note(
        case.case_id,
        "Shell company links the transfer to the FIR.",
        {"type": "entity", "id": entity["entity_id"]},
    )

    detail = workspace.case_detail(case.case_id)
    assert detail.case.case_id == case.case_id
    assert [item.entity_id for item in detail.entities] == [entity["entity_id"]]
    assert [item.edge_ref_id for item in detail.edge_refs] == [edge_ref.edge_ref_id]
    assert [item.note_id for item in detail.notes] == [note.note_id]

    # Invariant 12: adding the same relationship again reuses the single EdgeRef.
    again = workspace.add_relationship(case.case_id, relationship_id)
    assert again.edge_ref_id == edge_ref.edge_ref_id
    with get_session() as session:
        count = session.run(
            "MATCH (er:EdgeRef {relationship_id: $rid}) RETURN count(er) AS total",
            {"rid": relationship_id},
        ).single()
    assert count["total"] == 1

    # G2 degradation: no fabricated summary, case data still reachable.
    summary = workspace.generate_summary(case.case_id)
    assert summary.status == "llm_unavailable"
    assert workspace.case_detail(case.case_id).case.case_id == case.case_id


def test_case_rejects_entity_from_another_dataset(seeded_graph):
    workspace = CaseWorkspace(llm_client=_UnavailableLLM())
    case = workspace.create_case("Isolation check", DATASET)

    # Materialise an entity in the other dataset so the lookup can succeed.
    with get_session() as session:
        session.run(
            """
            MERGE (n:Person {entity_id: 'live-entity-1'})
            SET n.dataset = 'live_public', n.display_name = 'Public Figure',
                n.resolved_from = [], n.resolution_method = 'manual',
                n.created_at = '2024-01-01T00:00:00Z', n.updated_at = '2024-01-01T00:00:00Z'
            """
        )

    try:
        with pytest.raises(DatasetIsolationViolationError):
            workspace.add_entity(case.case_id, "live-entity-1")
    finally:
        with get_session() as session:
            session.run("MATCH (n {entity_id: 'live-entity-1'}) DETACH DELETE n")
