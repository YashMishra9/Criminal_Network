"""D1 — Analytics Service (DOC3 §7, DOC2 §9).

Computes degree centrality, betweenness centrality, PageRank, community
detection and shortest path over a graph snapshot built from the
`dataset`/`as_of`-scoped relationships the caller supplies.

Contract rules enforced here:
  - DOC3 §7: analytics never mixes `synthetic_demo` and `live_public` in one
    computation (Contract Invariant 2) — every relationship must carry the
    requested dataset, otherwise the computation is rejected.
  - DOC3 §2.4A / Contract Invariant 14: `as_of` filtering is *not* reimplemented
    here. The canonical predicates from `app.graph.queries`
    (`is_relationship_visible`, `is_entity_visible`) are reused verbatim.
  - DOC3 §1.12: the returned `AnalyticsResult` always carries `centrality` and
    `communities` for every visible entity; algorithms that were not requested
    report 0.0 rather than being omitted, so the response shape never varies.
  - DOC3 §7: a `ShortestPathResult` is returned only when `shortest_path` was
    requested; otherwise the second element of the tuple is `None`.

The service is pure compute: it never opens a Neo4j session. Callers (the
`/analytics` API router, the pattern rules) supply the graph snapshot, which
keeps the as_of/dataset scoping in exactly one place (C5/C6).
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

import networkx as nx

from app.contracts.analytics import (
    AnalyticsRequest,
    AnalyticsResult,
    CentralityEntry,
    CommunityEntry,
    ShortestPathResult,
)
from app.graph.queries import is_entity_visible, is_relationship_visible

logger = logging.getLogger(__name__)

DATASETS = frozenset({"synthetic_demo", "live_public"})
CENTRALITY_ALGORITHMS = ("degree", "betweenness", "pagerank")
SUPPORTED_ALGORITHMS = CENTRALITY_ALGORITHMS + ("community", "shortest_path")

# Louvain is randomised; a fixed seed keeps community assignments stable across
# runs so re-running detection does not churn Finding identity keys (DOC3 §1.8).
_COMMUNITY_SEED = 42


def _iso_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _read(source: Any, name: str, default: Any = None) -> Any:
    """Read a field from either a mapping row or a contract object."""
    if isinstance(source, Mapping):
        return source.get(name, default)
    return getattr(source, name, default)


class _Edge:
    """Normalised view over one relationship in the snapshot."""

    __slots__ = ("relationship_id", "from_entity_id", "to_entity_id", "valid_from", "valid_to")

    def __init__(self, relationship: Any) -> None:
        self.relationship_id = _read(relationship, "relationship_id")
        self.from_entity_id = _read(relationship, "from_entity_id")
        self.to_entity_id = _read(relationship, "to_entity_id")
        self.valid_from = _read(relationship, "valid_from")
        self.valid_to = _read(relationship, "valid_to")


class AnalyticsService:
    """DOC3 §7 analytics over a caller-supplied graph snapshot."""

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def compute(
        self,
        request: AnalyticsRequest,
        *,
        relationships: Sequence[Any],
        nodes: Optional[Iterable[str]] = None,
    ) -> Tuple[AnalyticsResult, Optional[ShortestPathResult]]:
        """Compute the requested algorithms.

        Args:
            request:       `AnalyticsRequest` (DOC3 §7) — dataset, as_of,
                           algorithms and optional shortest-path endpoints.
            relationships: relationships of the snapshot (contract objects or
                           graph rows) — the caller has already scoped them to
                           `request.dataset` via C5/C6.
            nodes:         optional entity IDs to include even when they have
                           no relationships (isolated entities, DOC3 §2.4A
                           rule 2b).

        Returns:
            `(AnalyticsResult, ShortestPathResult | None)`. The second element
            is populated only when `"shortest_path"` was requested.

        Raises:
            ValueError: invalid scope (dataset/algorithms/as_of) or a
                relationship from a different dataset (Contract Invariant 2).
        """
        self._validate_request(request)

        edges = [self._edge(relationship, request.dataset) for relationship in relationships]
        visible_edges = self._visible_edges(edges, request.as_of)
        entity_ids = self._entity_ids(visible_edges, edges, nodes, request.as_of)

        graph = self._build_graph(entity_ids, visible_edges)

        requested = set(request.algorithms)
        centrality_scores = self._centrality(graph, requested)
        communities = self._communities(graph, requested)

        centrality = [
            CentralityEntry(
                entity_id=entity_id,
                degree=centrality_scores["degree"].get(entity_id, 0.0),
                betweenness=centrality_scores["betweenness"].get(entity_id, 0.0),
                pagerank=centrality_scores["pagerank"].get(entity_id, 0.0),
            )
            for entity_id in entity_ids
        ]

        result = AnalyticsResult(
            computed_at=_iso_now(),
            dataset=request.dataset,
            as_of=request.as_of,
            centrality=centrality,
            communities=communities,
        )

        shortest_path = None
        if "shortest_path" in requested:
            shortest_path = self._shortest_path(
                graph, visible_edges, request.shortest_path_from, request.shortest_path_to
            )

        return result, shortest_path

    # ------------------------------------------------------------------
    # Validation / normalisation
    # ------------------------------------------------------------------

    def _validate_request(self, request: AnalyticsRequest) -> None:
        if request.dataset not in DATASETS:
            raise ValueError(
                f"dataset must be one of {sorted(DATASETS)}, got {request.dataset!r}"
            )

        if not request.algorithms:
            raise ValueError("at least one algorithm must be requested")

        unsupported = [name for name in request.algorithms if name not in SUPPORTED_ALGORITHMS]
        if unsupported:
            raise ValueError(f"unsupported algorithms: {unsupported}")

        if request.as_of is not None:
            try:
                datetime.fromisoformat(str(request.as_of).replace("Z", "+00:00"))
            except (TypeError, ValueError) as exc:
                raise ValueError("as_of must be an ISO-8601 timestamp") from exc

        if "shortest_path" in request.algorithms:
            if not request.shortest_path_from or not request.shortest_path_to:
                raise ValueError(
                    "shortest_path requires both shortest_path_from and shortest_path_to"
                )

    def _edge(self, relationship: Any, dataset: str) -> _Edge:
        edge = _Edge(relationship)
        for name in ("relationship_id", "from_entity_id", "to_entity_id"):
            value = getattr(edge, name)
            if not isinstance(value, str) or not value:
                raise ValueError(f"relationship is missing required field {name!r}")
        if not isinstance(edge.valid_from, str) or not edge.valid_from:
            raise ValueError(
                f"relationship {edge.relationship_id!r} is missing required valid_from (DOC3 §1.5)"
            )

        edge_dataset = _read(relationship, "dataset")
        if edge_dataset is not None and edge_dataset != dataset:
            # Contract Invariant 2 — never mix datasets in one computation.
            raise ValueError(
                f"relationship {edge.relationship_id!r} belongs to dataset "
                f"{edge_dataset!r}, not {dataset!r} (Contract Invariant 2)"
            )
        return edge

    # ------------------------------------------------------------------
    # as_of filtering — delegated to C5's canonical predicates
    # ------------------------------------------------------------------

    def _visible_edges(self, edges: Sequence[_Edge], as_of: Optional[str]) -> List[_Edge]:
        if as_of is None:
            return list(edges)
        return [
            edge
            for edge in edges
            if is_relationship_visible(edge.valid_from, edge.valid_to, as_of)
        ]

    def _entity_ids(
        self,
        visible_edges: Sequence[_Edge],
        all_edges: Sequence[_Edge],
        nodes: Optional[Iterable[str]],
        as_of: Optional[str],
    ) -> List[str]:
        """Entities in the snapshot, applying DOC3 §2.4A rule 2 when `as_of` is set."""
        candidates: List[str] = []

        def add(entity_id: Any) -> None:
            if isinstance(entity_id, str) and entity_id and entity_id not in candidates:
                candidates.append(entity_id)

        for entity_id in nodes or ():
            add(entity_id)
        for edge in all_edges:
            add(edge.from_entity_id)
            add(edge.to_entity_id)

        if as_of is None:
            return candidates

        totals: Dict[str, int] = {entity_id: 0 for entity_id in candidates}
        for edge in all_edges:
            for entity_id in (edge.from_entity_id, edge.to_entity_id):
                if entity_id in totals:
                    totals[entity_id] += 1

        visible: Dict[str, bool] = {entity_id: False for entity_id in candidates}
        for edge in visible_edges:
            for entity_id in (edge.from_entity_id, edge.to_entity_id):
                if entity_id in visible:
                    visible[entity_id] = True

        return [
            entity_id
            for entity_id in candidates
            if is_entity_visible(visible[entity_id], totals[entity_id])
        ]

    # ------------------------------------------------------------------
    # Graph construction
    # ------------------------------------------------------------------

    def _build_graph(self, entity_ids: Sequence[str], edges: Sequence[_Edge]) -> nx.Graph:
        graph = nx.Graph()
        graph.add_nodes_from(entity_ids)
        for edge in sorted(edges, key=lambda item: item.relationship_id):
            graph.add_edge(edge.from_entity_id, edge.to_entity_id)
        return graph

    # ------------------------------------------------------------------
    # Algorithms
    # ------------------------------------------------------------------

    def _centrality(
        self, graph: nx.Graph, requested: set
    ) -> Dict[str, Dict[str, float]]:
        scores: Dict[str, Dict[str, float]] = {
            "degree": {},
            "betweenness": {},
            "pagerank": {},
        }
        if graph.number_of_nodes() == 0:
            return scores

        if "degree" in requested:
            scores["degree"] = nx.degree_centrality(graph)
        if "betweenness" in requested:
            scores["betweenness"] = nx.betweenness_centrality(graph)
        if "pagerank" in requested:
            scores["pagerank"] = nx.pagerank(graph)

        return scores

    def _communities(self, graph: nx.Graph, requested: set) -> List[CommunityEntry]:
        if "community" not in requested or graph.number_of_nodes() == 0:
            return []

        partitions = nx.algorithms.community.louvain_communities(graph, seed=_COMMUNITY_SEED)

        # Community IDs are derived from membership, not discovery order, so the
        # same graph always yields the same IDs (DOC3 §1.8 finding stability).
        ordered = sorted(partitions, key=lambda members: min(members))
        entries: List[CommunityEntry] = []
        for index, members in enumerate(ordered):
            community_id = f"community_{index}"
            for entity_id in sorted(members):
                entries.append(CommunityEntry(entity_id=entity_id, community_id=community_id))
        return sorted(entries, key=lambda entry: (entry.community_id, entry.entity_id))

    def _shortest_path(
        self,
        graph: nx.Graph,
        edges: Sequence[_Edge],
        source: Optional[str],
        target: Optional[str],
    ) -> ShortestPathResult:
        if not source or not target:
            raise ValueError("shortest_path requires both shortest_path_from and shortest_path_to")

        if source not in graph or target not in graph:
            return ShortestPathResult(found=False, path_entity_ids=[], path_relationship_ids=[])

        try:
            entity_path = nx.shortest_path(graph, source=source, target=target)
        except nx.NetworkXNoPath:
            return ShortestPathResult(found=False, path_entity_ids=[], path_relationship_ids=[])

        by_pair: Dict[Tuple[str, str], str] = {}
        for edge in sorted(edges, key=lambda item: item.relationship_id):
            pair = tuple(sorted((edge.from_entity_id, edge.to_entity_id)))
            by_pair.setdefault(pair, edge.relationship_id)

        relationship_path: List[str] = []
        for left, right in zip(entity_path, entity_path[1:]):
            relationship_id = by_pair.get(tuple(sorted((left, right))))
            if relationship_id is None:  # pragma: no cover - graph is built from these edges
                return ShortestPathResult(found=False, path_entity_ids=[], path_relationship_ids=[])
            relationship_path.append(relationship_id)

        return ShortestPathResult(
            found=True,
            path_entity_ids=list(entity_path),
            path_relationship_ids=relationship_path,
        )
