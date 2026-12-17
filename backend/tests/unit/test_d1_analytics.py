"""Unit tests for D1 — Analytics Service (DOC3 §7, §1.12).

Each algorithm is checked against a hand-computed fixture graph, plus the
contract rules D1 owns: dataset scoping (Invariant 2), `as_of` filtering through
C5's canonical predicates (Invariant 14), and the shortest-path/centrality
result shapes.
"""

from __future__ import annotations

import pytest

from app.analytics.service import AnalyticsService
from app.contracts.analytics import AnalyticsRequest


def _rel(relationship_id, source, target, *, dataset="synthetic_demo", valid_from="2024-01-01T00:00:00Z", valid_to=None):
    return {
        "relationship_id": relationship_id,
        "from_entity_id": source,
        "to_entity_id": target,
        "dataset": dataset,
        "relationship_type": "CALLED",
        "valid_from": valid_from,
        "valid_to": valid_to,
    }


def _request(**kwargs):
    payload = {"dataset": "synthetic_demo", "algorithms": ["degree"]}
    payload.update(kwargs)
    return AnalyticsRequest(**payload)


# ---------------------------------------------------------------------------
# Degree centrality — hand-computed
# ---------------------------------------------------------------------------

def test_degree_centrality_matches_manual_calculation():
    # Path graph a - b - c: 3 nodes, degree 1, 2, 1 → normalised 0.5, 1.0, 0.5
    relationships = [_rel("r1", "a", "b"), _rel("r2", "b", "c")]
    service = AnalyticsService()

    result, shortest = service.compute(
        _request(algorithms=["degree"]), relationships=relationships
    )

    scores = {entry.entity_id: entry.degree for entry in result.centrality}
    assert scores == {"a": 0.5, "b": 1.0, "c": 0.5}
    assert shortest is None
    assert result.dataset == "synthetic_demo"
    assert result.as_of is None


def test_unrequested_centrality_algorithms_report_zero_not_missing():
    relationships = [_rel("r1", "a", "b")]
    result, _ = AnalyticsService().compute(
        _request(algorithms=["degree"]), relationships=relationships
    )

    entry = next(item for item in result.centrality if item.entity_id == "a")
    assert entry.betweenness == 0.0
    assert entry.pagerank == 0.0
    assert result.communities == []


# ---------------------------------------------------------------------------
# Betweenness centrality — hand-computed on a star
# ---------------------------------------------------------------------------

def test_betweenness_centrality_matches_manual_star_graph():
    # Star: centre "hub" with 3 leaves. Only hub lies on shortest paths between
    # leaf pairs: 3 pairs, normalised 3 / (4*3/2) = 1.0; leaves are 0.
    relationships = [_rel(f"r{i}", "hub", leaf) for i, leaf in enumerate(("l1", "l2", "l3"))]
    result, _ = AnalyticsService().compute(
        _request(algorithms=["betweenness"]), relationships=relationships
    )

    scores = {entry.entity_id: entry.betweenness for entry in result.centrality}
    assert scores["hub"] == pytest.approx(1.0)
    assert scores["l1"] == pytest.approx(0.0)
    assert scores["l2"] == pytest.approx(0.0)
    assert scores["l3"] == pytest.approx(0.0)


def test_betweenness_is_zero_on_a_triangle():
    relationships = [_rel("r1", "a", "b"), _rel("r2", "b", "c"), _rel("r3", "c", "a")]
    result, _ = AnalyticsService().compute(
        _request(algorithms=["betweenness"]), relationships=relationships
    )

    assert all(entry.betweenness == 0.0 for entry in result.centrality)


# ---------------------------------------------------------------------------
# PageRank
# ---------------------------------------------------------------------------

def test_pagerank_ranks_the_hub_highest_and_sums_to_one():
    relationships = [_rel(f"r{i}", "hub", leaf) for i, leaf in enumerate(("l1", "l2", "l3"))]
    result, _ = AnalyticsService().compute(
        _request(algorithms=["pagerank"]), relationships=relationships
    )

    scores = {entry.entity_id: entry.pagerank for entry in result.centrality}
    assert scores["hub"] == max(scores.values())
    assert sum(scores.values()) == pytest.approx(1.0)


# ---------------------------------------------------------------------------
# Community detection
# ---------------------------------------------------------------------------

def test_community_detection_finds_two_components_with_stable_ids():
    # Two disconnected pairs → two communities, IDs stable across runs.
    relationships = [_rel("r1", "a", "b"), _rel("r2", "c", "d")]
    request = _request(algorithms=["community"])

    first, _ = AnalyticsService().compute(request, relationships=relationships)
    second, _ = AnalyticsService().compute(request, relationships=relationships)

    communities = {entry.entity_id: entry.community_id for entry in first.communities}
    assert communities["a"] == communities["b"]
    assert communities["c"] == communities["d"]
    assert communities["a"] != communities["c"]
    assert first.communities == second.communities  # deterministic (DOC3 §1.8)


# ---------------------------------------------------------------------------
# Shortest path
# ---------------------------------------------------------------------------

def test_shortest_path_returns_ordered_entities_and_relationships():
    relationships = [
        _rel("r1", "a", "b"),
        _rel("r2", "b", "c"),
        _rel("r3", "a", "c"),
    ]
    result, shortest = AnalyticsService().compute(
        _request(
            algorithms=["shortest_path"],
            shortest_path_from="a",
            shortest_path_to="c",
        ),
        relationships=relationships,
    )

    assert shortest is not None
    assert shortest.found is True
    assert shortest.path_entity_ids == ["a", "c"]
    assert shortest.path_relationship_ids == ["r3"]
    assert result.centrality  # entities are still reported


def test_shortest_path_not_found_for_unknown_entity():
    relationships = [_rel("r1", "a", "b")]
    _, shortest = AnalyticsService().compute(
        _request(
            algorithms=["shortest_path"],
            shortest_path_from="a",
            shortest_path_to="missing",
        ),
        relationships=relationships,
    )

    assert shortest is not None
    assert shortest.found is False
    assert shortest.path_entity_ids == []


def test_shortest_path_requires_both_endpoints():
    with pytest.raises(ValueError, match="shortest_path requires"):
        AnalyticsService().compute(
            _request(algorithms=["shortest_path"], shortest_path_from="a"),
            relationships=[],
        )


# ---------------------------------------------------------------------------
# Contract rules: dataset scoping (Invariant 2) and as_of (Invariant 14)
# ---------------------------------------------------------------------------

def test_rejects_relationship_from_another_dataset():
    relationships = [_rel("r1", "a", "b", dataset="live_public")]
    with pytest.raises(ValueError, match="Contract Invariant 2"):
        AnalyticsService().compute(_request(), relationships=relationships)


def test_rejects_unknown_dataset_and_algorithm():
    service = AnalyticsService()
    with pytest.raises(ValueError, match="dataset must be"):
        service.compute(_request(dataset="combined"), relationships=[])
    # The algorithm enum is contract-typed (DOC3 §7), so an unknown value never
    # reaches the service — it fails AnalyticsRequest construction.
    with pytest.raises(ValueError, match="literal_error"):
        _request(algorithms=["closeness"])


def test_as_of_hides_relationships_that_start_later():
    relationships = [
        _rel("r1", "a", "b", valid_from="2024-01-01T00:00:00Z"),
        _rel("r2", "b", "c", valid_from="2024-06-01T00:00:00Z"),
    ]
    result, _ = AnalyticsService().compute(
        _request(as_of="2024-03-01T00:00:00Z"), relationships=relationships
    )

    scores = {entry.entity_id: entry.degree for entry in result.centrality}
    # Only r1 is visible, so c has no visible relationship and no relationship
    # total of its own beyond r2 → it is filtered out entirely (rule 2).
    assert "c" not in scores
    assert scores["a"] == pytest.approx(1.0)


def test_as_of_keeps_isolated_entities_visible():
    relationships = [_rel("r1", "a", "b", valid_from="2024-01-01T00:00:00Z")]
    result, _ = AnalyticsService().compute(
        _request(as_of="2024-03-01T00:00:00Z"),
        relationships=relationships,
        nodes=["lonely"],
    )

    assert "lonely" in {entry.entity_id for entry in result.centrality}
    assert {entry.entity_id: entry.degree for entry in result.centrality}["lonely"] == 0.0


def test_empty_graph_returns_empty_result():
    result, shortest = AnalyticsService().compute(
        _request(algorithms=["degree", "community"]), relationships=[]
    )
    assert result.centrality == []
    assert result.communities == []
    assert shortest is None
