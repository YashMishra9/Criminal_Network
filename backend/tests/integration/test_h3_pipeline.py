"""H3 — Pipeline-to-Graph Integration Test Suite (Sync 2 gate).

Task H3: Run H1's synthetic dataset through the full B→C pipeline and assert
that the result satisfies DOC3's invariants AND H1's answer key.

This IS the Sync 2 gate (H3 §12):
  "This task's test suite passing IS the definition of Sync 2 being reached."

All tests require a live Neo4j instance and a seeded graph.
They are guarded by @pytest.mark.neo4j_live (skipped in CI unless Neo4j is available).

IMPORTANT (H3 §17): 'it ran without crashing' is NOT sufficient — tests must assert
against H1's answer key, specifically:
  - H1's known-alias groups resolve to SINGLE CanonicalEntity records.
  - Every relationship has a non-empty evidence chain (Invariant 1).
  - EvidenceResolver.for_entity() round-trips correctly.

Setup:
  If the graph is not yet seeded, tests will attempt to run seed_demo.py first.
  This requires NEO4J_URI / NEO4J_USER / NEO4J_PASSWORD to be set in the environment.
"""

import json
import importlib.util
import subprocess
import sys
from pathlib import Path
from typing import Dict, List

import pytest

# ---------------------------------------------------------------------------
# Skip guard — all H3 tests require live Neo4j
# ---------------------------------------------------------------------------

REPO_ROOT = Path(__file__).resolve().parents[3]

def _neo4j_reachable() -> bool:
    from app.graph.connection import health_check
    try:
        return health_check()
    except Exception:
        return False

pytestmark = pytest.mark.neo4j_live

# Applied per-test via the fixture below to allow collection without errors
requires_neo4j = pytest.mark.skipif(
    not _neo4j_reachable(),
    reason="Neo4j not available — skipping H3 integration tests (Sync 2 gate)",
)


# ---------------------------------------------------------------------------
# Load H1 answer key
# ---------------------------------------------------------------------------

ANSWER_KEY_PATH = REPO_ROOT / "data" / "synthetic" / "answer_key.json"
SYNTHETIC_DATA_PATH = REPO_ROOT / "data" / "synthetic"


def _load_answer_key() -> Dict:
    with open(ANSWER_KEY_PATH, encoding="utf-8") as f:
        return json.load(f)


def _load_seed_demo():
    seed_path = REPO_ROOT / "scripts" / "seed_demo.py"
    spec = importlib.util.spec_from_file_location("seed_demo_h3", seed_path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Unable to load seeder module at {seed_path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _offline_pipeline():
    from app.ingestion.synthetic_adapter import SyntheticAdapter

    seed_demo = _load_seed_demo()
    records, entities_by_record, relationships_by_record = seed_demo._load_and_extract(
        SyntheticAdapter()
    )
    entities, decisions = seed_demo._resolve_entities(entities_by_record)
    return (
        seed_demo,
        records,
        entities_by_record,
        relationships_by_record,
        entities,
        decisions,
    )


def _record_ids_for(raw_mention: Dict) -> List[str]:
    source_path = SYNTHETIC_DATA_PATH / raw_mention["source_file"]
    with open(source_path, encoding="utf-8") as f:
        source_data = json.load(f)
    if "records" in raw_mention:
        return raw_mention["records"]
    if "record_id" in raw_mention:
        return [raw_mention["record_id"]]
    if isinstance(source_data, list):
        return [record["record_id"] for record in source_data]
    return [source_data["record_id"]]


def _expected_mention_groups(
    answer_key: Dict,
    entities_by_record: Dict,
) -> tuple[int, Dict[str, set], List[str]]:
    expected_count = 0
    groups: Dict[str, set] = {}
    missing: List[str] = []
    for canonical in answer_key["canonical_entities"]:
        mention_ids = set()
        for raw_mention in canonical["raw_mentions"]:
            for record_id in _record_ids_for(raw_mention):
                expected_count += 1
                matches = [
                    mention
                    for mention in entities_by_record.get(record_id, [])
                    if mention.entity_type == canonical["entity_type"]
                    and mention.raw_text.casefold()
                    == raw_mention["raw_text"].casefold()
                ]
                if not matches:
                    missing.append(
                        f"{canonical['expected_entity_id']}:{record_id}:"
                        f"{raw_mention['raw_text']}"
                    )
                mention_ids.update(mention.mention_id for mention in matches)
        groups[canonical["expected_entity_id"]] = mention_ids
    return expected_count, groups, missing


# ---------------------------------------------------------------------------
# Seed fixture — runs seed_demo.py once per test session
# ---------------------------------------------------------------------------

@pytest.fixture(scope="session", autouse=True)
def ensure_seeded():
    """Run the idempotent demo seeder before live graph assertions."""
    if not _neo4j_reachable():
        return

    seed_script = REPO_ROOT / "scripts" / "seed_demo.py"
    result = subprocess.run(
        [sys.executable, str(seed_script)],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, (
        f"seed_demo.py failed:\nSTDOUT:\n{result.stdout}\nSTDERR:\n{result.stderr}"
    )


# ---------------------------------------------------------------------------
# Helper: query Neo4j directly for integration assertions
# ---------------------------------------------------------------------------

def _run_query(cypher: str, params: dict = None):
    from app.graph.connection import get_session
    params = params or {}
    with get_session() as session:
        result = session.run(cypher, params)
        return list(result)


def _database_entity_membership() -> Dict[str, set]:
    rows = _run_query(
        """
        MATCH (n {dataset: $dataset})
        WHERE n.entity_id IS NOT NULL AND NOT n:ResolutionDecision
        RETURN n.entity_id AS entity_id, n.resolved_from AS resolved_from
        """,
        {"dataset": "synthetic_demo"},
    )
    membership: Dict[str, set] = {}
    for row in rows:
        for mention_id in row["resolved_from"] or []:
            membership.setdefault(mention_id, set()).add(row["entity_id"])
    return membership


def _group_entity_ids(expected_groups: Dict[str, set], membership: Dict[str, set]):
    return {
        expected_id: {
            entity_id
            for mention_id in mention_ids
            for entity_id in membership.get(mention_id, set())
        }
        for expected_id, mention_ids in expected_groups.items()
    }


# ===========================================================================
# Offline B4→B7 validation — no Neo4j required
# ===========================================================================

def test_offline_pipeline_resolves_all_answer_key_mentions_into_18_groups():
    """Run B4→B7 and validate every H1 answer-key mention and canonical group."""
    (
        _,
        records,
        entities_by_record,
        _,
        entities,
        _,
    ) = _offline_pipeline()
    answer_key = _load_answer_key()
    expected_count, expected_groups, missing = _expected_mention_groups(
        answer_key, entities_by_record
    )

    mention_to_entity = {}
    for entity in entities:
        for mention_id in entity.resolved_from:
            previous = mention_to_entity.setdefault(mention_id, entity.entity_id)
            assert previous == entity.entity_id, (
                f"Mention {mention_id!r} belongs to multiple canonical entities"
            )

    unresolved = []
    group_entity_ids = {}
    for expected_entity_id, mention_ids in expected_groups.items():
        ids = {mention_to_entity[mid] for mid in mention_ids if mid in mention_to_entity}
        unresolved.extend(sorted(mention_ids - set(mention_to_entity)))
        group_entity_ids[expected_entity_id] = ids

    assert len(records) == 31
    assert expected_count == 96
    assert len(expected_groups) == 18
    assert len(answer_key["expected_relationships"]) == 23
    assert not missing, f"Missing extracted answer-key mentions: {missing}"
    assert not unresolved, f"Unresolved answer-key mention IDs: {unresolved}"
    split_groups = {
        expected_id: sorted(ids)
        for expected_id, ids in group_entity_ids.items()
        if len(ids) != 1
    }
    assert not split_groups, f"Answer-key groups did not resolve to one entity: {split_groups}"
    merged_groups = {}
    for expected_id, ids in group_entity_ids.items():
        for entity_id in ids:
            merged_groups.setdefault(entity_id, []).append(expected_id)
    cross_group_merges = {
        entity_id: group_ids
        for entity_id, group_ids in merged_groups.items()
        if len(group_ids) > 1
    }
    assert not cross_group_merges, (
        f"Distinct answer-key groups were merged: {cross_group_merges}"
    )


def test_seed_resolution_ids_are_stable_across_identical_b7_runs():
    """Repeated B7 resolution yields the same persisted entity and decision IDs."""
    seed_demo, _, entity_mentions, _, _, _ = _offline_pipeline()

    entities_first, decisions_first = seed_demo._resolve_entities(entity_mentions)
    entities_second, decisions_second = seed_demo._resolve_entities(entity_mentions)

    assert {entity.entity_id for entity in entities_first} == {
        entity.entity_id for entity in entities_second
    }
    assert {decision.decision_id for decision in decisions_first} == {
        decision.decision_id for decision in decisions_second
    }
    assert len({entity.entity_id for entity in entities_first}) == len(entities_first)
    assert len({decision.decision_id for decision in decisions_first}) == len(
        decisions_first
    )


# ===========================================================================
# H3 §11: Every written Relationship has a non-empty evidence chain (Invariant 1)
# ===========================================================================

@requires_neo4j
def test_every_relationship_has_an_edge_ref():
    """Every domain relationship must have exactly one EdgeRef (Invariant 12)."""
    # Find domain relationships that have no EdgeRef via relationship_id match
    cypher = """
    MATCH ()-[r]-()
    WHERE r.dataset = 'synthetic_demo'
      AND r.relationship_id IS NOT NULL
    WITH r.relationship_id AS rel_id
    WHERE NOT EXISTS {
        MATCH (er:EdgeRef {relationship_id: rel_id})
    }
    RETURN count(rel_id) AS missing_edge_refs
    """
    rows = _run_query(cypher)
    missing = rows[0]["missing_edge_refs"] if rows else 0
    assert missing == 0, (
        f"{missing} synthetic_demo relationships have no EdgeRef "
        "(Contract Invariant 12 — DOC3 §6.5)"
    )


@requires_neo4j
def test_every_edge_ref_has_at_least_one_supports_edge():
    """Every EdgeRef must have at least one Evidence-[:SUPPORTS]->EdgeRef edge (Invariant 1)."""
    cypher = """
    MATCH (er:EdgeRef {dataset: 'synthetic_demo'})
    WHERE NOT EXISTS {
        MATCH (ev:Evidence)-[:SUPPORTS]->(er)
    }
    RETURN count(er) AS unsupported_edge_refs
    """
    rows = _run_query(cypher)
    unsupported = rows[0]["unsupported_edge_refs"] if rows else 0
    assert unsupported == 0, (
        f"{unsupported} EdgeRefs in synthetic_demo have no incoming SUPPORTS edge "
        "(Contract Invariant 1 — DOC3 §15)"
    )


@requires_neo4j
def test_relationships_have_non_empty_evidence_ids_property():
    """Every domain relationship node must have evidence_ids property with ≥1 entry."""
    cypher = """
    MATCH ()-[r]-()
    WHERE r.dataset = 'synthetic_demo'
      AND r.relationship_id IS NOT NULL
      AND (r.evidence_ids IS NULL OR size(r.evidence_ids) = 0)
    RETURN count(r) AS bad_rels
    """
    rows = _run_query(cypher)
    bad = rows[0]["bad_rels"] if rows else 0
    assert bad == 0, (
        f"{bad} relationships have empty evidence_ids "
        "(Contract Invariant 1 — DOC3 §1.5)"
    )


# ===========================================================================
# H3 §11: H1 answer-key aliases resolve to single CanonicalEntity records
# ===========================================================================

@requires_neo4j
def test_all_96_answer_key_mentions_persist_in_18_canonical_groups():
    """Every H1 answer-key mention must map to exactly one persisted entity."""
    _, _, entities_by_record, _, _, _ = _offline_pipeline()
    answer_key = _load_answer_key()
    expected_count, expected_groups, missing = _expected_mention_groups(
        answer_key, entities_by_record
    )
    database_membership = _database_entity_membership()
    database_groups = _group_entity_ids(expected_groups, database_membership)
    missing_from_graph = sorted(
        mention_id
        for mention_ids in expected_groups.values()
        for mention_id in mention_ids
        if not database_membership.get(mention_id)
    )
    split_groups = {
        expected_id: sorted(entity_ids)
        for expected_id, entity_ids in database_groups.items()
        if len(entity_ids) != 1
    }

    assert expected_count == 96
    assert len(expected_groups) == 18
    assert not missing, f"Missing extracted answer-key mentions: {missing}"
    assert not missing_from_graph, (
        f"Answer-key mention IDs absent from graph: {missing_from_graph}"
    )
    assert not split_groups, f"Answer-key groups were split: {split_groups}"
    merged_groups = {}
    for expected_id, entity_ids in database_groups.items():
        for entity_id in entity_ids:
            merged_groups.setdefault(entity_id, []).append(expected_id)
    cross_group_merges = {
        entity_id: group_ids
        for entity_id, group_ids in merged_groups.items()
        if len(group_ids) > 1
    }
    assert not cross_group_merges, (
        f"Distinct answer-key groups were merged: {cross_group_merges}"
    )


@requires_neo4j
def test_expected_relationships_have_all_answer_key_evidence():
    """Each expected H1 relationship and its listed source records must be persisted."""
    _, _, entities_by_record, _, _, _ = _offline_pipeline()
    answer_key = _load_answer_key()
    _, expected_groups, missing_mentions = _expected_mention_groups(
        answer_key, entities_by_record
    )
    assert not missing_mentions, f"Missing extracted mentions: {missing_mentions}"
    group_entity_ids = _group_entity_ids(
        expected_groups, _database_entity_membership()
    )

    rows = _run_query(
        """
        MATCH (from)-[r]->(to)
        WHERE r.dataset = $dataset AND r.relationship_id IS NOT NULL
        OPTIONAL MATCH (ev:Evidence {dataset: $dataset})
            -[:SUPPORTS]->(:EdgeRef {relationship_id: r.relationship_id})
        RETURN from.entity_id AS from_id, type(r) AS relationship_type,
               to.entity_id AS to_id, collect(DISTINCT ev.source_id) AS source_ids
        """,
        {"dataset": "synthetic_demo"},
    )
    evidence_by_relationship = {}
    for row in rows:
        key = (row["from_id"], row["relationship_type"], row["to_id"])
        evidence_by_relationship.setdefault(key, set()).update(
            source_id for source_id in row["source_ids"] if source_id
        )

    missing = []
    for expected in answer_key["expected_relationships"]:
        from_ids = group_entity_ids.get(expected["from"], set())
        to_ids = group_entity_ids.get(expected["to"], set())
        if len(from_ids) != 1 or len(to_ids) != 1:
            missing.append(
                f"{expected['from']} -{expected['type']}-> {expected['to']}: "
                "expected endpoint group is not canonical"
            )
            continue
        relationship_key = (
            next(iter(from_ids)),
            expected["type"],
            next(iter(to_ids)),
        )
        actual_sources = evidence_by_relationship.get(relationship_key, set())
        absent_sources = set(expected["evidence"]) - actual_sources
        if absent_sources:
            missing.append(
                f"{expected['from']} -{expected['type']}-> {expected['to']}: "
                f"missing evidence sources {sorted(absent_sources)}"
            )

    assert not missing, (
        f"{len(missing)} H1 answer-key relationships are incomplete:\n"
        + "\n".join(missing)
    )


@requires_neo4j
def test_phone_number_entities_count():
    """H1 answer key: 4 distinct Phone canonical entities after resolution."""
    expected_phones = {
        entity["canonical_display_name"]
        for entity in _load_answer_key()["canonical_entities"]
        if entity["entity_type"] == "Phone"
    }
    cypher = """
    MATCH (p:Phone {dataset: 'synthetic_demo'})
    RETURN p.display_name AS display_name
    """
    rows = _run_query(cypher)
    found = {r["display_name"] for r in rows}
    missing = expected_phones - found
    assert not missing, (
        f"Expected Phone entities not found: {missing}. "
        "H1 answer key lists 4 canonical phones."
    )


@requires_neo4j
def test_at_least_four_person_entities():
    """Every expected Person group from H1 must be represented in the graph."""
    cypher = """
    MATCH (p:Person {dataset: 'synthetic_demo'})
    RETURN count(p) AS cnt
    """
    rows = _run_query(cypher)
    count = rows[0]["cnt"] if rows else 0
    expected_count = sum(
        entity["entity_type"] == "Person"
        for entity in _load_answer_key()["canonical_entities"]
    )
    assert count >= expected_count, (
        f"Expected at least {expected_count} Person entities, got {count}"
    )


# ===========================================================================
# H3 §11: EvidenceResolver.for_entity() round-trips correctly
# ===========================================================================

@requires_neo4j
def test_for_entity_round_trips_a_representative_answer_key_entity():
    """EvidenceResolver.for_entity() follows the DOC3 provenance path."""
    from app.evidence.resolver import EvidenceResolver

    _, _, entities_by_record, _, entities, _ = _offline_pipeline()
    answer_key = _load_answer_key()
    _, expected_groups, missing = _expected_mention_groups(
        answer_key, entities_by_record
    )
    assert not missing, f"Missing extracted mentions: {missing}"
    representative = next(
        canonical for canonical in answer_key["canonical_entities"]
        if canonical["entity_type"] == "Person"
    )
    group_mentions = expected_groups[representative["expected_entity_id"]]
    entity_id = next(
        entity.entity_id for entity in entities
        if group_mentions.intersection(entity.resolved_from)
    )
    rows = _run_query(
        "MATCH (n {entity_id: $entity_id, dataset: $dataset}) "
        "RETURN n.entity_id AS entity_id",
        {"entity_id": entity_id, "dataset": "synthetic_demo"},
    )
    assert rows, f"Expected entity {entity_id!r} is not in the seeded graph"

    evidence_list = EvidenceResolver().for_entity(entity_id)
    assert evidence_list, (
        f"for_entity({entity_id!r}) returned no Evidence via RESOLVED_FROM→BASED_ON"
    )
    for ev in evidence_list:
        assert ev.source_id, "Evidence.source_id must not be empty (DOC3 §9.2)"
        assert ev.source_type, "Evidence.source_type must not be empty (DOC3 §9.2)"
        assert ev.dataset == "synthetic_demo"


@requires_neo4j
def test_for_relationship_returns_evidence():
    """EvidenceResolver.for_relationship() returns ≥1 Evidence for a sample relationship."""
    from app.evidence.resolver import EvidenceResolver

    resolver = EvidenceResolver()
    # Get any domain relationship from the synthetic dataset
    cypher = """
    MATCH ()-[r]-()
    WHERE r.dataset = 'synthetic_demo' AND r.relationship_id IS NOT NULL
    RETURN r.relationship_id AS relationship_id LIMIT 1
    """
    rows = _run_query(cypher)
    if not rows:
        pytest.skip("No relationships in graph — did seed run?")

    rel_id = rows[0]["relationship_id"]
    evidence_list = resolver.for_relationship(rel_id)
    assert evidence_list, (
        f"for_relationship({rel_id!r}) returned empty list — "
        "every relationship must be backed by ≥1 Evidence (Invariant 1)"
    )


@requires_neo4j
def test_for_resolution_decision_returns_evidence():
    """EvidenceResolver.for_resolution_decision() returns ≥1 Evidence for a sample decision."""
    from app.evidence.resolver import EvidenceResolver

    resolver = EvidenceResolver()
    cypher = """
    MATCH (n {dataset: $dataset})-[:RESOLVED_FROM]->(rd:ResolutionDecision)
    RETURN rd.decision_id AS decision_id LIMIT 1
    """
    rows = _run_query(cypher, {"dataset": "synthetic_demo"})
    if not rows:
        pytest.skip("No ResolutionDecision nodes — did seed run?")

    dec_id = rows[0]["decision_id"]
    evidence_list = resolver.for_resolution_decision(dec_id)
    assert evidence_list, (
        f"for_resolution_decision({dec_id!r}) returned empty list — "
        "the BASED_ON edge must link to ≥1 Evidence (DOC3 §2.5)"
    )


# ===========================================================================
# DOC3 §2.5: Provenance chain is queryable end-to-end
# ===========================================================================

@requires_neo4j
def test_resolved_from_edges_exist():
    """Every CanonicalEntity must have at least one RESOLVED_FROM edge to a ResolutionDecision."""
    cypher = """
    MATCH (n {dataset: 'synthetic_demo'})
    WHERE n.entity_id IS NOT NULL
      AND NOT n:ResolutionDecision
      AND NOT EXISTS {
          MATCH (n)-[:RESOLVED_FROM]->(:ResolutionDecision)
      }
    RETURN count(n) AS orphaned_entities
    """
    rows = _run_query(cypher)
    orphaned = rows[0]["orphaned_entities"] if rows else 0
    assert orphaned == 0, (
        f"{orphaned} CanonicalEntity nodes have no RESOLVED_FROM edge — "
        "DOC3 §2.5: every entity must be traceable to a ResolutionDecision"
    )


@requires_neo4j
def test_based_on_edges_exist():
    """Every ResolutionDecision must have at least one BASED_ON edge to an Evidence."""
    cypher = """
    MATCH (n {dataset: 'synthetic_demo'})-[:RESOLVED_FROM]->(rd:ResolutionDecision)
    WHERE NOT EXISTS {
        MATCH (rd)-[:BASED_ON]->(:Evidence {dataset: 'synthetic_demo'})
    }
    RETURN count(rd) AS orphaned_decisions
    """
    rows = _run_query(cypher)
    orphaned = rows[0]["orphaned_decisions"] if rows else 0
    assert orphaned == 0, (
        f"{orphaned} ResolutionDecision nodes have no BASED_ON edge — "
        "DOC3 §2.5: CanonicalEntity→ResolutionDecision→Evidence chain must be complete"
    )


@requires_neo4j
def test_evidence_nodes_have_required_properties():
    """Every Evidence node must have evidence_id, source_id, source_type, dataset (DOC3 §9.2)."""
    cypher = """
    MATCH (ev:Evidence {dataset: 'synthetic_demo'})
    WHERE ev.evidence_id IS NULL
       OR ev.source_id IS NULL
       OR ev.source_type IS NULL
    RETURN count(ev) AS bad_evidence
    """
    rows = _run_query(cypher)
    bad = rows[0]["bad_evidence"] if rows else 0
    assert bad == 0, (
        f"{bad} Evidence nodes are missing required properties "
        "(DOC3 §9.2: source_id, source_type, dataset required)"
    )


# ===========================================================================
# Dataset isolation: a graph relationship may not cross dataset boundaries.
# ===========================================================================

@requires_neo4j
def test_graph_relationships_do_not_cross_datasets():
    """Seeding synthetic data must not connect synthetic and live graph nodes."""
    cypher = """
    MATCH (from)-[r]->(to)
    WHERE from.dataset IS NOT NULL
      AND to.dataset IS NOT NULL
      AND from.dataset <> to.dataset
    RETURN count(r) AS cross_dataset_relationships
    """
    rows = _run_query(cypher)
    count = rows[0]["cross_dataset_relationships"] if rows else 0
    assert count == 0, (
        f"Found {count} cross-dataset relationships "
        "(Contract Invariant 2 — DOC3 §15)"
    )


@requires_neo4j
def test_all_entity_nodes_carry_dataset_property():
    """Every CanonicalEntity node must carry a dataset property (DOC3 §6.7)."""
    cypher = """
    MATCH (n)
    WHERE n.entity_id IS NOT NULL
      AND NOT n:ResolutionDecision
      AND n.dataset IS NULL
    RETURN count(n) AS missing_dataset
    """
    rows = _run_query(cypher)
    missing = rows[0]["missing_dataset"] if rows else 0
    assert missing == 0, (
        f"{missing} CanonicalEntity nodes are missing dataset property "
        "(DOC3 §6.7 requires dataset on every node)"
    )


def _synthetic_graph_snapshot():
    params = {"dataset": "synthetic_demo"}
    node_rows = _run_query(
        """
        MATCH (n {dataset: $dataset})
        RETURN labels(n) AS labels, count(n) AS count
        ORDER BY labels
        """,
        params,
    )
    decision_rows = _run_query(
        """
        MATCH (n {dataset: $dataset})-[:RESOLVED_FROM]->(rd:ResolutionDecision)
        RETURN count(DISTINCT rd) AS count
        """,
        params,
    )
    domain_relationship_rows = _run_query(
        """
        MATCH ()-[r]->()
        WHERE r.dataset = $dataset
        RETURN type(r) AS relationship_type, count(r) AS count
        ORDER BY relationship_type
        """,
        params,
    )
    evidence_link_rows = _run_query(
        """
        MATCH (ev:Evidence {dataset: $dataset})-[r]->()
        RETURN type(r) AS relationship_type, count(r) AS count
        ORDER BY relationship_type
        """,
        params,
    )
    decision_evidence_rows = _run_query(
        """
        MATCH (n {dataset: $dataset})-[:RESOLVED_FROM]->
              (rd:ResolutionDecision)-[r:BASED_ON]->(:Evidence {dataset: $dataset})
        RETURN count(r) AS count
        """,
        params,
    )
    return (
        tuple((tuple(row["labels"]), row["count"]) for row in node_rows),
        decision_rows[0]["count"] if decision_rows else 0,
        tuple(
            (row["relationship_type"], row["count"])
            for row in domain_relationship_rows
        ),
        tuple(
            (row["relationship_type"], row["count"])
            for row in evidence_link_rows
        ),
        decision_evidence_rows[0]["count"] if decision_evidence_rows else 0,
    )


@requires_neo4j
def test_repeated_seed_does_not_duplicate_graph_data():
    """Two identical seeds preserve node, decision, relationship, and evidence counts."""
    seed_demo = _load_seed_demo()
    seed_demo.seed()
    first_snapshot = _synthetic_graph_snapshot()

    seed_demo.seed()
    second_snapshot = _synthetic_graph_snapshot()

    assert second_snapshot == first_snapshot, (
        "Repeated synthetic seeding changed graph counts; entity, decision, "
        "relationship, EdgeRef, or evidence writes are not idempotent"
    )


# ===========================================================================
# Graph Write Layer C2+C3 integration tests (live Neo4j)
# ===========================================================================

@requires_neo4j
def test_write_evidence_idempotency():
    """C3 §12: writing the same (source_id, dataset) twice yields exactly one Evidence node."""
    from app.graph.write_layer import write_evidence, evidence_from_raw_record

    source_id = f"h3_idempotency_test_{__import__('uuid').uuid4().hex[:8]}"
    ev = evidence_from_raw_record(
        record_id=source_id,
        dataset="synthetic_demo",
        source_type="FIR",
        ingested_at="2024-01-01T00:00:00Z",
    )
    # Write twice
    result1 = write_evidence(ev)
    result2 = write_evidence(ev)

    # Both must return the same evidence_id
    assert result1.evidence_id == result2.evidence_id, (
        "write_evidence must be idempotent: same (source_id, dataset) → same evidence_id"
    )

    # Verify exactly one Evidence node exists for this source_id
    rows = _run_query(
        "MATCH (ev:Evidence {source_id: $sid}) RETURN count(ev) AS cnt",
        {"sid": source_id},
    )
    count = rows[0]["cnt"] if rows else 0
    assert count == 1, (
        f"Expected exactly 1 Evidence node for source_id={source_id!r}, got {count}"
    )

    # Cleanup
    _run_query(
        "MATCH (ev:Evidence {source_id: $sid}) DELETE ev",
        {"sid": source_id},
    )


@requires_neo4j
def test_write_relationship_creates_exactly_one_edge_ref():
    """C2 §12/§13: writing the same relationship_id twice does not duplicate its EdgeRef."""
    import uuid
    from app.contracts.entity import CanonicalEntity
    from app.contracts.relationship import Relationship
    from app.graph.write_layer import (
        write_entity, write_evidence, write_relationship, evidence_from_raw_record
    )

    now = "2024-01-01T00:00:00Z"
    ent1_id = f"h3_test_ent_{uuid.uuid4().hex[:8]}"
    ent2_id = f"h3_test_ent_{uuid.uuid4().hex[:8]}"
    rel_id = f"h3_test_rel_{uuid.uuid4().hex[:8]}"
    src_id = f"h3_test_src_{uuid.uuid4().hex[:8]}"

    # Write two minimal test entities
    for eid in [ent1_id, ent2_id]:
        write_entity(CanonicalEntity(
            entity_id=eid, entity_type="Person", dataset="synthetic_demo",
            display_name=f"H3 Test {eid}", resolved_from=[f"m_{eid}"],
            resolution_method="exact_match", created_at=now, updated_at=now,
        ))

    # Write evidence
    ev = evidence_from_raw_record(src_id, "synthetic_demo", "FIR", now)
    ev = write_evidence(ev)

    # Write relationship
    rel = Relationship(
        relationship_id=rel_id, relationship_type="MET",
        from_entity_id=ent1_id, to_entity_id=ent2_id,
        dataset="synthetic_demo", valid_from=now,
        evidence_ids=[ev.evidence_id], created_at=now, updated_at=now,
    )
    write_relationship(rel, evidence_list=[ev])
    # Write again — must not create a second EdgeRef
    write_relationship(rel, evidence_list=[ev])

    rows = _run_query(
        "MATCH (er:EdgeRef {relationship_id: $rid}) RETURN count(er) AS cnt",
        {"rid": rel_id},
    )
    count = rows[0]["cnt"] if rows else 0
    assert count == 1, (
        f"Expected exactly 1 EdgeRef for relationship_id={rel_id!r}, got {count} "
        "(Contract Invariant 12)"
    )

    # Cleanup test data
    _run_query(
        "MATCH (n) WHERE n.entity_id IN $ids OR n.source_id = $sid DETACH DELETE n",
        {"ids": [ent1_id, ent2_id], "sid": src_id},
    )
    _run_query(
        "MATCH (er:EdgeRef {relationship_id: $rid}) DETACH DELETE er",
        {"rid": rel_id},
    )
