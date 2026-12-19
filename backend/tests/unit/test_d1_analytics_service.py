from __future__ import annotations

import math

import networkx as nx
import pytest

from app.analytics.service import AnalyticsService
from app.contracts.analytics import AnalyticsRequest


@pytest.fixture
def fixture_relationships():
    return [
        {
            "relationship_id": "r1",
            "relationship_type": "CALLED",
            "from_entity_id": "A",
            "to_entity_id": "B",
            "dataset": "synthetic_demo",
            "valid_from": "2024-01-01T00:00:00Z",
            "valid_to": None,
        },
        {
            "relationship_id": "r2",
            "relationship_type": "CALLED",
            "from_entity_id": "B",
            "to_entity_id": "C",
            "dataset": "synthetic_demo",
            "valid_from": "2024-01-02T00:00:00Z",
            "valid_to": None,
        },
        {
            "relationship_id": "r3",
            "relationship_type": "CALLED",
            "from_entity_id": "C",
            "to_entity_id": "D",
            "dataset": "synthetic_demo",
            "valid_from": "2024-01-03T00:00:00Z",
            "valid_to": None,
        },
        {
            "relationship_id": "r4",
            "relationship_type": "CALLED",
            "from_entity_id": "D",
            "to_entity_id": "E",
            "dataset": "synthetic_demo",
            "valid_from": "2024-01-04T00:00:00Z",
            "valid_to": "2024-02-01T00:00:00Z",
        },
        {
            "relationship_id": "r5",
            "relationship_type": "CALLED",
            "from_entity_id": "B",
            "to_entity_id": "D",
            "dataset": "synthetic_demo",
            "valid_from": "2024-01-05T00:00:00Z",
            "valid_to": "2024-03-01T00:00:00Z",
        },
        {
            "relationship_id": "r6",
            "relationship_type": "CALLED",
            "from_entity_id": "E",
            "to_entity_id": "F",
            "dataset": "synthetic_demo",
            "valid_from": "2024-01-06T00:00:00Z",
            "valid_to": None,
        },
    ]


def _assert_entry_for_entity(entries, entity_id):
    for entry in entries:
        if entry.entity_id == entity_id:
            return entry
    raise AssertionError(f"No entry for {entity_id}")


def test_degree_centrality_matches_fixture(fixture_relationships):
    service = AnalyticsService()
    req = AnalyticsRequest(
        dataset="synthetic_demo",
        algorithms=["degree"],
    )

    result, shortest = service.compute(req, relationships=fixture_relationships)

    assert shortest is None
    degree = {entry.entity_id: entry.degree for entry in result.centrality}
    assert degree == {
        "A": 1.0,
        "B": 3.0,
        "C": 2.0,
        "D": 3.0,
        "E": 2.0,
        "F": 1.0,
    }


def test_betweenness_and_pagerank_match_fixture(fixture_relationships):
    service = AnalyticsService()
    req = AnalyticsRequest(
        dataset="synthetic_demo",
        algorithms=["betweenness", "pagerank"],
    )

    result, _ = service.compute(req, relationships=fixture_relationships)

    graph = nx.Graph()
    for rel in fixture_relationships:
        if rel["dataset"] != "synthetic_demo":
            continue
        if rel["valid_from"] is None:
            continue
        graph.add_edge(rel["from_entity_id"], rel["to_entity_id"])

    expected_betweenness = nx.betweenness_centrality(graph)
    expected_pagerank = nx.pagerank(graph)

    for entry in result.centrality:
        assert math.isclose(entry.betweenness, expected_betweenness[entry.entity_id], rel_tol=1e-6)
        assert math.isclose(entry.pagerank, expected_pagerank[entry.entity_id], rel_tol=1e-6)


def test_community_detection_is_dataset_scoped_and_stable(fixture_relationships):
    service = AnalyticsService()
    req = AnalyticsRequest(
        dataset="synthetic_demo",
        algorithms=["community"],
    )

    result, _ = service.compute(req, relationships=fixture_relationships)

    communities = {entry.entity_id: entry.community_id for entry in result.communities}
    assert communities["A"] == communities["B"] == communities["C"] == communities["D"] == communities["E"] == communities["F"]


def test_shortest_path_returns_relationship_ids(fixture_relationships):
    service = AnalyticsService()
    req = AnalyticsRequest(
        dataset="synthetic_demo",
        algorithms=["shortest_path"],
        shortest_path_from="A",
        shortest_path_to="F",
    )

    _, shortest = service.compute(req, relationships=fixture_relationships)

    assert shortest is not None
    assert shortest.found is True
    assert shortest.path_entity_ids == ["A", "B", "D", "E", "F"]
    assert shortest.path_relationship_ids == ["r1", "r5", "r4", "r6"]


def test_as_of_filter_uses_c5_semantics(fixture_relationships):
    service = AnalyticsService()
    req = AnalyticsRequest(
        dataset="synthetic_demo",
        as_of="2024-01-03T12:00:00Z",
        algorithms=["degree"],
    )

    result, _ = service.compute(req, relationships=fixture_relationships)

    degree = {entry.entity_id: entry.degree for entry in result.centrality}
    assert degree["A"] == 1.0
    assert degree["B"] == 2.0
    assert degree["C"] == 2.0
    assert degree["D"] == 1.0
    assert set(degree) == {"A", "B", "C", "D"}


def test_dataset_mismatch_is_rejected(fixture_relationships):
    service = AnalyticsService()
    req = AnalyticsRequest(
        dataset="synthetic_demo",
        algorithms=["degree"],
    )

    with pytest.raises(ValueError):
        service.compute(
            req,
            relationships=[
                {
                    "relationship_id": "x1",
                    "relationship_type": "CALLED",
                    "from_entity_id": "X",
                    "to_entity_id": "Y",
                    "dataset": "live_public",
                    "valid_from": "2024-01-01T00:00:00Z",
                    "valid_to": None,
                }
            ],
        )


def test_pagerank_falls_back_when_scipy_unavailable(monkeypatch, fixture_relationships):
    """Slim Docker images without numpy/scipy still compute accurate PageRank."""
    graph = nx.Graph()
    for rel in fixture_relationships:
        graph.add_edge(rel["from_entity_id"], rel["to_entity_id"])
    expected_pagerank = nx.pagerank(graph)

    def _missing_scipy(_graph):
        raise ModuleNotFoundError("No module named 'scipy'")

    monkeypatch.setattr(nx, "pagerank", _missing_scipy)

    service = AnalyticsService()
    req = AnalyticsRequest(dataset="synthetic_demo", algorithms=["pagerank"])
    result, _ = service.compute(req, relationships=fixture_relationships)

    for entry in result.centrality:
        assert math.isclose(entry.pagerank, expected_pagerank[entry.entity_id], rel_tol=1e-5)
