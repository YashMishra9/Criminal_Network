"use client";

/**
 * app/page.tsx — Criminal Network Analysis dashboard shell (E1).
 *
 * Client Component: data is fetched at runtime, not at build time.
 * This matches the DOC2 §4 SPA architecture and ensures mock mode works
 * correctly without requiring env vars to be set during `next build`.
 *
 * E2 — NetworkView (Cytoscape.js graph visualisation)
 * E3 — EntityPanel / EvidencePanel (entity detail + evidence chain)
 * E4 — Timeline (Network Time Machine) + AnalyticsPanel (analytics + findings)
 * E5 — FiltersAndSearch (entity/rel/source/community/pattern filters + search)
 *      Filter state is owned here and propagated to every dependent component
 *      (E5.md §11): NetworkView, Timeline, and AnalyticsPanel all re-query
 *      with the active filters when they change.
 */

import { useEffect, useState, useCallback, useRef } from "react";
import {
  getGraph,
  getPatterns,
  getAnalytics,
  getEvidence,
  getIngestionStatus,
  getShortestPath,
  searchEntities,
  isMockMode,
} from "../lib/api-client";
import type {
  AdapterDescriptor,
  CanonicalEntity,
  Relationship,
  Finding,
  AnalyticsResult,
  ShortestPathResult,
} from "../lib/types";
import NetworkView from "../components/NetworkView/NetworkView";
import EntityPanel from "../components/EntityPanel/EntityPanel";
import Timeline from "../components/Timeline/Timeline";
import AnalyticsPanel from "../components/AnalyticsPanel/AnalyticsPanel";
import FiltersAndSearch from "../components/FiltersAndSearch/FiltersAndSearch";
import AskTheNetwork from "../components/AskTheNetwork/AskTheNetwork";
import CaseWorkspace from "../components/CaseWorkspace/CaseWorkspace";
import {
  DEFAULT_FILTERS,
  isDefaultFilters,
  type FilterState,
  toGraphParams,
  toSearchParams,
} from "../state/filters";

// ---------------------------------------------------------------------------
// Types
// ---------------------------------------------------------------------------

interface DashboardData {
  entities: CanonicalEntity[];
  relationships: Relationship[];
  findings: Finding[];
  analytics: AnalyticsResult | null;
}

const DATASET = "synthetic_demo";

// ---------------------------------------------------------------------------
// Page component
// ---------------------------------------------------------------------------

export default function DashboardPage() {
  const [data, setData] = useState<DashboardData | null>(null);
  const [baselineRelationships, setBaselineRelationships] = useState<
    Relationship[] | null
  >(null);
  const [adapters, setAdapters] = useState<AdapterDescriptor[]>([]);
  const [error, setError] = useState<string | null>(null);
  const [graphLoading, setGraphLoading] = useState(true);
  const requestSeqRef = useRef(0);

  // E4: as_of state from the Timeline slider
  const [asOf, setAsOf] = useState<string | null>(null);

  // E5: shared filter/search state — owned here, propagated to all dependents
  const [filters, setFilters] = useState<FilterState>(DEFAULT_FILTERS);

  // E2/E3: entity and relationship selection — drives EntityPanel + CaseWorkspace
  const [selectedEntityId, setSelectedEntityId] = useState<string | null>(null);
  const [selectedRelationshipId, setSelectedRelationshipId] = useState<string | null>(null);

  // W2 / E2: shortest-path finder state
  const [pathFromId, setPathFromId] = useState<string>("");
  const [pathToId, setPathToId] = useState<string>("");
  const [shortestPath, setShortestPath] = useState<ShortestPathResult | null>(null);
  const [pathLoading, setPathLoading] = useState(false);
  const [pathError, setPathError] = useState<string | null>(null);

  /**
   * Fetch graph data (entities + relationships + analytics summary) when
   * either asOf or filters change.  Analytics and Patterns are additionally
   * managed inside AnalyticsPanel (which re-fetches when its `asOf` prop
   * changes), but we also keep a summary copy here for the stats display.
   *
   * When a search query is active we call searchEntities to get the filtered
   * entity list; otherwise we call getGraph.
   */
  const fetchData = useCallback(
    (currentAsOf: string | null, currentFilters: FilterState) => {
      const requestId = ++requestSeqRef.current;
      setGraphLoading(true);

      const graphParams = toGraphParams(currentFilters, DATASET, currentAsOf);
      const searchParams = toSearchParams(currentFilters, DATASET);

      Promise.all([
        getGraph(graphParams),
        currentFilters.q
          ? searchEntities(searchParams).then((r) => r.results)
          : Promise.resolve(null),
        getPatterns({ dataset: DATASET, as_of: currentAsOf ?? undefined }),
        getAnalytics({ dataset: DATASET, as_of: currentAsOf ?? undefined }),
      ])
        .then(async ([graphData, searchResults, patternsData, analyticsData]) => {
          let entities = graphData.entities;
          if (searchResults !== null) {
            const matchedIds = new Set(searchResults.map((e) => e.entity_id));
            entities = entities.filter((e) => matchedIds.has(e.entity_id));
          }

          const visibleEntityIds = new Set(entities.map((e) => e.entity_id));
          let visibleRelationships = graphData.relationships.filter(
            (r) =>
              visibleEntityIds.has(r.from_entity_id) &&
              visibleEntityIds.has(r.to_entity_id)
          );

          if (currentFilters.source_type && visibleRelationships.length > 0) {
            const filtered = await Promise.all(
              visibleRelationships.map(async (rel) => {
                const { evidence } = await getEvidence({
                  relationship_id: rel.relationship_id,
                });
                const hasSource = evidence.some(
                  (ev) =>
                    ev.source_type === currentFilters.source_type &&
                    (rel.evidence_ids.length === 0 ||
                      rel.evidence_ids.includes(ev.evidence_id))
                );
                return hasSource ? rel : null;
              })
            );
            visibleRelationships = filtered.filter(
              (r): r is Relationship => r !== null
            );
            const relParticipantIds = new Set(
              visibleRelationships.flatMap((r) => [
                r.from_entity_id,
                r.to_entity_id,
              ])
            );
            entities = entities.filter((e) => relParticipantIds.has(e.entity_id));
          } else if (currentFilters.source_type) {
            visibleRelationships = [];
            entities = [];
          }

          if (requestId !== requestSeqRef.current) return;

          if (currentAsOf === null && isDefaultFilters(currentFilters)) {
            setBaselineRelationships(visibleRelationships);
          }

          setData({
            entities,
            relationships: visibleRelationships,
            findings: patternsData.findings,
            analytics: analyticsData,
          });
          setError(null);
        })
        .catch((err: unknown) => {
          if (requestId !== requestSeqRef.current) return;
          setError(err instanceof Error ? err.message : "Failed to load data");
        })
        .finally(() => {
          if (requestId === requestSeqRef.current) {
            setGraphLoading(false);
          }
        });
    },
    []
  );

  // Initial load + configured adapter summary (DOC1 §11 criterion #10)
  useEffect(() => {
    fetchData(null, DEFAULT_FILTERS);
    getIngestionStatus()
      .then((res) => setAdapters(res.adapters))
      .catch(() => setAdapters([]));
  }, [fetchData]);

  /** E4: Timeline change — update as_of and re-fetch */
  const handleAsOfChange = useCallback(
    (newAsOf: string | null) => {
      setAsOf(newAsOf);
      setShortestPath(null);
      setPathError(null);
      fetchData(newAsOf, filters);
    },
    [fetchData, filters]
  );

  /** E5: Filter change — update filters and re-fetch all dependents */
  const handleFiltersChange = useCallback(
    (newFilters: FilterState) => {
      setFilters(newFilters);
      // Clear selection when filters change — selected entity may no longer be
      // visible in the filtered graph (E5.md §11 consistency requirement).
      setSelectedEntityId(null);
      setSelectedRelationshipId(null);
      setShortestPath(null);
      setPathError(null);
      fetchData(asOf, newFilters);
    },
    [fetchData, asOf]
  );

  /** W2 / DOC3 §12.5A: Trace shortest path between two selected entities */
  const handleTraceShortestPath = useCallback(() => {
    if (!pathFromId || !pathToId) return;
    setPathLoading(true);
    setPathError(null);
    getShortestPath({
      dataset: DATASET,
      as_of: asOf ?? undefined,
      shortest_path_from: pathFromId,
      shortest_path_to: pathToId,
    })
      .then((result) => {
        setShortestPath(result);
      })
      .catch((err: unknown) => {
        setPathError(
          err instanceof Error ? err.message : "Failed to compute shortest path"
        );
        setShortestPath(null);
      })
      .finally(() => setPathLoading(false));
  }, [pathFromId, pathToId, asOf]);

  const handleClearShortestPath = useCallback(() => {
    setShortestPath(null);
    setPathError(null);
  }, []);

  /** E2: Node tap — select entity and clear any prior relationship selection */
  const handleSelectEntity = useCallback((entityId: string) => {
    setSelectedEntityId((prev) => (prev === entityId ? null : entityId));
    setSelectedRelationshipId(null);
  }, []);

  /** E2: Edge tap — select relationship and clear any prior entity selection */
  const handleSelectRelationship = useCallback((relationshipId: string) => {
    setSelectedRelationshipId((prev) => (prev === relationshipId ? null : relationshipId));
    setSelectedEntityId(null);
  }, []);

  // -------------------------------------------------------------------------
  // Derived values for community/pattern filter dropdowns
  // -------------------------------------------------------------------------

  const availableCommunities: string[] = data?.analytics
    ? [...new Set(data.analytics.communities.map((c) => c.community_id))].sort()
    : [];

  const availablePatterns: { rule_id: string; rule_name: string }[] =
    data?.findings
      ? [
          ...new Map(
            data.findings.map((f) => [f.rule_id, { rule_id: f.rule_id, rule_name: f.rule_name }])
          ).values(),
        ]
      : [];

  const communityCount = data?.analytics
    ? new Set(data.analytics.communities.map((c) => c.community_id)).size
    : 0;

  // Derive EntityType / RelationshipType filter Sets for NetworkView (E5 → E2 wiring)
  const entityTypeFilterSet = new Set(
    filters.entity_types.map((t) => t)
  ) as Parameters<typeof NetworkView>[0]["entityTypeFilter"];
  const relationshipTypeFilterSet = new Set(
    filters.relationship_types.map((t) => t)
  ) as Parameters<typeof NetworkView>[0]["relationshipTypeFilter"];

  // -------------------------------------------------------------------------
  // Render
  // -------------------------------------------------------------------------

  if (error) {
    return (
      <main className="p-6">
        <p className="text-red-400">Error: {error}</p>
      </main>
    );
  }

  if (!data) {
    return (
      <main className="p-6">
        <p className="text-gray-400">Loading…</p>
      </main>
    );
  }

  return (
    <main className="p-6 space-y-8">
      <header>
        <h1 className="text-2xl font-bold tracking-tight">
          Criminal Network Analysis
        </h1>
        <p className="text-sm text-gray-400 mt-1">
          Dataset: <span className="font-mono">{DATASET}</span>
          {isMockMode() && (
            <span className="ml-2 px-2 py-0.5 rounded bg-yellow-800 text-yellow-200 text-xs">
              MOCK MODE
            </span>
          )}
        </p>
      </header>

      {/* E5 — FiltersAndSearch (wired into shared state — propagates to all panels) */}
      <section
        aria-label="Filters and Search"
        data-testid="filters-section"
      >
        <FiltersAndSearch
          filters={filters}
          onFiltersChange={handleFiltersChange}
          availableCommunities={availableCommunities}
          availablePatterns={availablePatterns}
          loading={graphLoading}
        />
      </section>

      {/* E2 — NetworkView: interactive Cytoscape.js graph (GAP-1 fix) */}
      <section
        aria-label="Network Graph"
        data-testid="network-graph-section"
      >
        <div
          className="mb-3 flex flex-wrap items-center gap-2 rounded-lg bg-gray-800 px-3 py-2 text-sm"
          data-testid="shortest-path-controls"
        >
          <span className="font-medium text-gray-200">Shortest Path (W2):</span>
          <select
            aria-label="Shortest path source entity"
            data-testid="shortest-path-from"
            value={pathFromId}
            onChange={(e) => setPathFromId(e.target.value)}
            className="rounded border border-gray-700 bg-gray-900 px-2 py-1 text-gray-100"
          >
            <option value="">From entity...</option>
            {data.entities.map((entity) => (
              <option key={entity.entity_id} value={entity.entity_id}>
                {entity.display_name} ({entity.entity_type})
              </option>
            ))}
          </select>
          <select
            aria-label="Shortest path target entity"
            data-testid="shortest-path-to"
            value={pathToId}
            onChange={(e) => setPathToId(e.target.value)}
            className="rounded border border-gray-700 bg-gray-900 px-2 py-1 text-gray-100"
          >
            <option value="">To entity...</option>
            {data.entities.map((entity) => (
              <option key={entity.entity_id} value={entity.entity_id}>
                {entity.display_name} ({entity.entity_type})
              </option>
            ))}
          </select>
          <button
            type="button"
            data-testid="trace-shortest-path-button"
            onClick={handleTraceShortestPath}
            disabled={!pathFromId || !pathToId || pathLoading}
            className="rounded bg-blue-600 px-3 py-1 font-medium text-white hover:bg-blue-500 disabled:cursor-not-allowed disabled:opacity-50"
          >
            {pathLoading ? "Tracing..." : "Trace Path"}
          </button>
          {shortestPath && (
            <button
              type="button"
              data-testid="clear-shortest-path-button"
              onClick={handleClearShortestPath}
              className="rounded bg-gray-700 px-2 py-1 text-gray-200 hover:bg-gray-600"
            >
              Clear
            </button>
          )}
          {pathError && (
            <span className="text-red-400" role="alert">
              {pathError}
            </span>
          )}
          {shortestPath && !pathError && (
            <span
              data-testid="shortest-path-status"
              className="text-xs text-gray-300"
            >
              {shortestPath.found
                ? `Path (${Math.max(0, shortestPath.path_entity_ids.length - 1)} hop(s)): ${shortestPath.path_entity_ids
                    .map(
                      (id) =>
                        data.entities.find((e) => e.entity_id === id)
                          ?.display_name ?? id
                    )
                    .join(" -> ")}`
                : "No connecting path found between the selected entities."}
            </span>
          )}
        </div>
        <NetworkView
          entities={data.entities}
          relationships={data.relationships}
          entityTypeFilter={entityTypeFilterSet}
          relationshipTypeFilter={relationshipTypeFilterSet}
          highlightPath={shortestPath?.found ? shortestPath.path_entity_ids : []}
          onSelectEntity={handleSelectEntity}
          onSelectRelationship={handleSelectRelationship}
        />
      </section>

      {/* E3 — EntityPanel: entity detail + evidence, shown when an entity is selected (GAP-1 fix) */}
      {selectedEntityId && (
        <section
          aria-label="Entity Details"
          data-testid="entity-detail-section"
        >
          <EntityPanel
            entityId={selectedEntityId}
            onClose={() => {
              setSelectedEntityId(null);
              setSelectedRelationshipId(null);
            }}
          />
        </section>
      )}

      {/* E6 — AskTheNetwork (chat-style NL query, all four AskResponse variants) */}
      <section
        aria-label="Ask the Network"
        data-testid="ask-section"
      >
        <AskTheNetwork asOf={asOf} dataset={DATASET} />
      </section>

      {/* Network summary stats */}
      <section aria-label="Network summary">
        <h2 className="text-lg font-semibold mb-3">Network</h2>
        <div className="grid grid-cols-2 gap-4 sm:grid-cols-4">
          <StatCard label="Entities" value={data.entities.length} />
          <StatCard label="Relationships" value={data.relationships.length} />
          <StatCard label="Findings" value={data.findings.length} />
          <StatCard label="Communities" value={communityCount} />
        </div>
      </section>

      {/* E4 — Timeline (Network Time Machine) */}
      <section
        aria-label="Network Time Machine"
        data-testid="timeline-section"
      >
        <Timeline
          relationships={baselineRelationships ?? data.relationships}
          asOf={asOf}
          onAsOfChange={handleAsOfChange}
          loading={graphLoading}
        />
      </section>

      {/* Entity list — filtered by FiltersAndSearch */}
      <section aria-label="Entities">
        <h2 className="text-lg font-semibold mb-3">
          Entities
          {data.entities.length > 0 && (
            <span className="ml-2 text-sm font-normal text-gray-400">
              ({data.entities.length})
            </span>
          )}
        </h2>
        {data.entities.length === 0 ? (
          <p className="text-slate-500 italic text-sm">
            No entities match the current filters.
          </p>
        ) : (
          <ul className="space-y-2" data-testid="entity-list">
            {data.entities.map((entity) => (
              <li
                key={entity.entity_id}
                data-testid="entity-list-item"
                className="flex items-center gap-3 rounded-lg bg-gray-800 px-4 py-2"
              >
                <span className="text-xs font-mono px-2 py-0.5 rounded bg-gray-700 text-gray-300">
                  {entity.entity_type}
                </span>
                <span className="font-medium">{entity.display_name}</span>
                <span className="ml-auto text-xs text-gray-500 font-mono">
                  {entity.entity_id}
                </span>
              </li>
            ))}
          </ul>
        )}
      </section>

      {/* E4 — AnalyticsPanel (analytics + findings) */}
      <section
        aria-label="Analytics and Investigative Leads"
        data-testid="analytics-section"
      >
        <AnalyticsPanel asOf={asOf} dataset={DATASET} />
      </section>

      {/* E7 — CaseWorkspace: selection from NetworkView/EntityPanel wired in (GAP-1 fix) */}
      <section
        aria-label="Case Workspace"
        data-testid="case-workspace-section"
      >
        <CaseWorkspace
          dataset={DATASET}
          selectedEntityId={selectedEntityId}
          selectedRelationshipId={selectedRelationshipId}
        />
      </section>

      {/* B1–B4 / DOC1 §11 #10 — Configured Ingestion Source Adapters */}
      {adapters.length > 0 && (
        <section
          aria-label="Ingestion Sources"
          data-testid="ingestion-status-section"
          className="rounded-lg bg-gray-800 p-4 text-xs text-slate-300 space-y-2"
        >
          <h2 className="text-sm font-semibold text-slate-100">
            Configured Source Adapters
          </h2>
          <ul className="grid gap-2 sm:grid-cols-2">
            {adapters.map((adapter) => (
              <li
                key={adapter.adapter_id}
                data-testid={`adapter-status-${adapter.adapter_id}`}
                className="flex items-center justify-between rounded border border-gray-700 bg-gray-900 px-3 py-2"
              >
                <div>
                  <span className="font-mono text-slate-100">
                    {adapter.adapter_id}
                  </span>
                  <span className="ml-2 text-slate-400">
                    {adapter.source_type} · {adapter.mode}
                  </span>
                </div>
                <span
                  className={
                    adapter.enabled
                      ? "rounded bg-green-900 px-2 py-0.5 text-green-200"
                      : "rounded bg-gray-700 px-2 py-0.5 text-slate-300"
                  }
                >
                  {adapter.enabled ? "enabled" : "disabled"}
                </span>
              </li>
            ))}
          </ul>
        </section>
      )}
    </main>
  );
}

function StatCard({ label, value }: { label: string; value: number }) {
  return (
    <div className="rounded-lg bg-gray-800 px-4 py-3">
      <p className="text-2xl font-bold">{value}</p>
      <p className="text-sm text-gray-400">{label}</p>
    </div>
  );
}
