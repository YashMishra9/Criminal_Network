"""D1 — Analytics Service.

This module implements the DOC3 §7 analytics contract using a lightweight
NetworkX-backed graph over the dataset-scoped relationship set. It stays aligned
with the single C5 implementation of the as_of temporal rule by importing and
using the shared build_as_of_filter / is_relationship_visible helpers.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Iterable, Mapping, Sequence

import networkx as nx

from app.contracts.analytics import (
    AnalyticsRequest,
    AnalyticsResult,
    CentralityEntry,
    CommunityEntry,
    ShortestPathResult,
)
from app.graph.queries import build_as_of_filter, is_relationship_visible


def _as_iso8601_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _pure_python_pagerank(
    graph: nx.Graph,
    *,
    alpha: float = 0.85,
    max_iter: int = 100,
    tol: float = 1.0e-6,
) -> dict[str, float]:
    """Power-iteration PageRank requiring no numpy/scipy runtime dependency."""
    if not graph.nodes:
        return {}
    nodes = list(graph.nodes)
    n = len(nodes)
    ranks = {node: 1.0 / n for node in nodes}
    dangling_nodes = [node for node in nodes if graph.degree(node) == 0]
    base = (1.0 - alpha) / n

    for _ in range(max_iter):
        prev = ranks
        ranks = dict.fromkeys(nodes, base)
        dangling_sum = alpha * sum(prev[node] for node in dangling_nodes) / n
        for node in nodes:
            ranks[node] += dangling_sum
            deg = graph.degree(node)
            if deg > 0:
                share = alpha * prev[node] / deg
                for neighbor in graph.neighbors(node):
                    ranks[neighbor] += share
        err = sum(abs(ranks[node] - prev[node]) for node in nodes)
        if err < n * tol:
            return ranks
    return ranks


def _compute_pagerank(graph: nx.Graph) -> dict[str, float]:
    """Compute PageRank without requiring optional numpy/scipy packages."""
    try:
        return nx.pagerank(graph)
    except (ImportError, ModuleNotFoundError):
        return _pure_python_pagerank(graph)


def _read_value(mapping: Mapping[str, Any], *keys: str, default: Any = None) -> Any:
    for key in keys:
        if key in mapping:
            return mapping[key]
    return default


class AnalyticsService:
    """Compute analytics over dataset-scoped graphs.

    The service is intentionally small and deterministic. It accepts either a
    prebuilt NetworkX graph, an adjacency mapping, or a list of relationship-like
    objects/dicts. When relationship objects are supplied, the service applies the
    exact C5 temporal visibility semantics for the `as_of` filter before running
    the graph algorithms.
    """

    def compute(
        self,
        request: AnalyticsRequest,
        *,
        graph: Any = None,
        relationships: Iterable[Any] | None = None,
        nodes: Iterable[str] | None = None,
    ) -> tuple[AnalyticsResult, ShortestPathResult | None]:
        result = self.compute_analytics(
            request,
            graph=graph,
            relationships=relationships,
            nodes=nodes,
        )

        shortest = None
        if "shortest_path" in request.algorithms:
            shortest = self.compute_shortest_path(
                request,
                graph=graph,
                relationships=relationships,
                nodes=nodes,
            )

        return result, shortest

    def compute_analytics(
        self,
        request: AnalyticsRequest,
        *,
        graph: Any = None,
        relationships: Iterable[Any] | None = None,
        nodes: Iterable[str] | None = None,
    ) -> AnalyticsResult:
        working_graph, _ = self._build_graph(
            request,
            graph=graph,
            relationships=relationships,
            nodes=nodes,
        )

        if not working_graph.nodes:
            return AnalyticsResult(
                computed_at=_as_iso8601_now(),
                dataset=request.dataset,
                as_of=request.as_of,
                centrality=[],
                communities=[],
            )

        degree_scores = dict(working_graph.degree())
        betweenness_scores = nx.betweenness_centrality(working_graph)
        pagerank_scores = _compute_pagerank(working_graph)

        centrality: list[CentralityEntry] = []
        for entity_id in sorted(working_graph.nodes):
            centrality.append(
                CentralityEntry(
                    entity_id=entity_id,
                    degree=float(degree_scores.get(entity_id, 0)),
                    betweenness=float(betweenness_scores.get(entity_id, 0.0)),
                    pagerank=float(pagerank_scores.get(entity_id, 0.0)),
                )
            )

        communities: list[CommunityEntry] = []
        if "community" in request.algorithms:
            connected_parts = list(nx.connected_components(working_graph))
            for index, component in enumerate(sorted(connected_parts, key=lambda part: sorted(part))):
                community_id = f"community_{index}"
                for entity_id in sorted(component):
                    communities.append(CommunityEntry(entity_id=entity_id, community_id=community_id))

        return AnalyticsResult(
            computed_at=_as_iso8601_now(),
            dataset=request.dataset,
            as_of=request.as_of,
            centrality=centrality,
            communities=communities,
        )

    def compute_shortest_path(
        self,
        request: AnalyticsRequest,
        *,
        graph: Any = None,
        relationships: Iterable[Any] | None = None,
        nodes: Iterable[str] | None = None,
    ) -> ShortestPathResult:
        if request.shortest_path_from is None or request.shortest_path_to is None:
            raise ValueError(
                "shortest_path_from and shortest_path_to are required when shortest_path is requested"
            )

        working_graph, edge_lookup = self._build_graph(
            request,
            graph=graph,
            relationships=relationships,
            nodes=nodes,
        )

        source = request.shortest_path_from
        target = request.shortest_path_to

        if source not in working_graph or target not in working_graph:
            return ShortestPathResult(found=False, path_entity_ids=[], path_relationship_ids=[])

        try:
            path = nx.shortest_path(working_graph, source, target)
        except nx.NetworkXNoPath:
            return ShortestPathResult(found=False, path_entity_ids=[], path_relationship_ids=[])

        path_relationship_ids: list[str] = []
        for left, right in zip(path, path[1:]):
            key = tuple(sorted((left, right)))
            rel_id = edge_lookup.get(key)
            if rel_id is None:
                rel_id = edge_lookup.get((left, right))
            if rel_id is None:
                rel_id = edge_lookup.get((right, left))
            if rel_id is not None:
                path_relationship_ids.append(rel_id)

        return ShortestPathResult(
            found=True,
            path_entity_ids=path,
            path_relationship_ids=path_relationship_ids,
        )

    def _build_graph(
        self,
        request: AnalyticsRequest,
        *,
        graph: Any = None,
        relationships: Iterable[Any] | None = None,
        nodes: Iterable[str] | None = None,
    ) -> tuple[nx.Graph, dict[tuple[str, str], str]]:
        if request.as_of is not None:
            _ = build_as_of_filter(request.as_of, dataset_param="dataset")

        working_graph = nx.Graph()
        edge_lookup: dict[tuple[str, str], str] = {}

        if nodes is not None:
            working_graph.add_nodes_from(nodes)

        if graph is not None:
            if isinstance(graph, nx.Graph):
                working_graph = graph.copy()
            elif isinstance(graph, Mapping):
                for node, neighbors in graph.items():
                    working_graph.add_node(node)
                    for neighbor in neighbors:
                        working_graph.add_edge(node, neighbor)
            else:
                if self._looks_like_relationship_list(graph):
                    relationships = list(graph)
                else:
                    for item in graph:
                        if not isinstance(item, (str, bytes)):
                            self._add_relationship_to_graph(
                                working_graph,
                                edge_lookup,
                                request,
                                item,
                            )

        if relationships is not None:
            for relationship in relationships:
                self._add_relationship_to_graph(
                    working_graph,
                    edge_lookup,
                    request,
                    relationship,
                )

        return working_graph, edge_lookup

    @staticmethod
    def _looks_like_relationship_list(value: Any) -> bool:
        if not isinstance(value, Sequence) or isinstance(value, (str, bytes)):
            return False
        if not value:
            return False
        first = value[0]
        return isinstance(first, Mapping) and (
            "from_entity_id" in first or "source_entity_id" in first
        ) and ("to_entity_id" in first or "target_entity_id" in first)

    def _add_relationship_to_graph(
        self,
        graph: nx.Graph,
        edge_lookup: dict[tuple[str, str], str],
        request: AnalyticsRequest,
        relationship: Any,
    ) -> None:
        if hasattr(relationship, "model_dump"):
            relationship = relationship.model_dump()

        if not isinstance(relationship, Mapping):
            return

        dataset = _read_value(relationship, "dataset", default="")
        if dataset and dataset != request.dataset:
            raise ValueError(
                f"Cannot compute analytics across datasets in one request: {dataset} != {request.dataset}"
            )

        if request.as_of is not None:
            valid_from = _read_value(relationship, "valid_from", default=None)
            valid_to = _read_value(relationship, "valid_to", default=None)
            if valid_from is not None and not is_relationship_visible(valid_from, valid_to, request.as_of):
                return

        source = _read_value(relationship, "from_entity_id", "source_entity_id", default=None)
        target = _read_value(relationship, "to_entity_id", "target_entity_id", default=None)
        if source is None or target is None:
            return

        graph.add_node(source)
        graph.add_node(target)
        graph.add_edge(source, target)

        relationship_id = _read_value(relationship, "relationship_id", default=None)
        if relationship_id is not None:
            edge_lookup[tuple(sorted((source, target)))] = relationship_id


__all__ = ["AnalyticsService"]