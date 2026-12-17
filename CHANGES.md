# CHANGES — completing the build plan (Tracks D1, G, H)

This branch finishes the work the approved documents define and fixes the defects
that stopped the committed code from running. Nothing was redesigned and no new
technology was introduced: the only new dependency is `networkx`, which DOC1
FR15 names explicitly as an allowed analytics library.

## What was missing or broken

| # | Problem | Effect |
|---|---|---|
| 1 | `app/analytics/service.py` (D1) did not exist, but `api/analytics.py` imported it | `import app.main` failed; 7 test modules could not be collected; the whole API was down |
| 2 | `AnalyticsRequest` (DOC3 §7) was imported in two modules but never defined | analytics endpoints and the bridge-entity rule could not construct a request |
| 3 | Track G was absent: no `app/cases/workspace.py`, and `api/cases.py` was six 501 stubs | no case could be created; `GET /cases/{id}/summary` never worked |
| 4 | `GET /evidence` and both `/ingestion` endpoints were 501 stubs | the dashboard's evidence panel and ingestion panel had nothing to call |
| 5 | `scripts/run_pattern_detection.py`, `scripts/reset_graph.py`, `backend/tests/contract/`, the H5 drift check | DOC4 §2 layout incomplete; no invariant guard, no drift guard |
| 6 | Graph write layer matched relationship endpoints by `entity_id` alone | also matched `ResolutionDecision` nodes (they carry `entity_id`, DOC3 §1.7): a seeded graph produced **53,706** edges instead of 28, with duplicate `relationship_id`s — breaking Invariants 9 and 12 |
| 7 | `write_entity` never set the `entity_type` property | `/entities/search` and `/graph` read that property and returned **nothing** on a real graph |
| 8 | Organisation extraction ignored `persons_of_interest[].company`, company names in free text, and corporate vehicle owners | the "Khanna Enterprises" alias group merged 1 mention instead of 10; a company was labelled a Person |
| 9 | FastAPI body-validation failures returned a bare `422 {"detail": ...}` | DOC3 §13 requires `400 validation_error` in the `ErrorResponse` envelope |
| 10 | `reset_graph` / `seed_demo --clear` left orphaned `ResolutionDecision` and `Note` nodes | repeated seeding accumulated unreachable provenance nodes |

## What was built

- **D1 — Analytics Service** (`backend/app/analytics/service.py`): degree,
  betweenness, PageRank, Louvain communities and shortest path over a
  caller-supplied snapshot; `as_of` filtering reuses C5's predicates
  (Invariant 14); cross-dataset input is rejected (Invariant 2); community IDs
  are derived from membership so they are stable across runs (Invariant 15).
- **`AnalyticsRequest`** added to `backend/app/contracts/analytics.py` exactly as
  DOC3 §7 defines it.
- **G1/G2 — Case Workspace** (`backend/app/cases/workspace.py`): create case,
  add/remove entity, add/remove relationship (looks up and reuses the existing
  `EdgeRef`, never creates one — Invariant 12), add evidence, add notes with an
  optional single `ABOUT` target, `case_detail()` for the read endpoint, and
  `generate_summary()` that hands the LLM only the assembled case context and
  degrades to a typed `llm_unavailable` result. Every association checks the
  dataset first and raises `dataset_isolation_violation` (Invariant 11).
- **G3 — `/cases` endpoints** (`backend/app/api/cases.py`) per DOC3 §12.9,
  surfacing the typed errors through A6's envelope.
- **§12.7 `GET /evidence`** (`backend/app/api/evidence.py`): one selector at a
  time, resolved only through `EvidenceResolver`; a missing object is
  `not_found`, so an empty list always means "genuinely no evidence".
- **§12.10 ingestion** (`backend/app/api/ingestion.py`) plus
  `backend/app/ingestion/pipeline.py`: `POST /ingestion/run` drives
  adapter → extraction → resolution → graph writes and reports the counts;
  `GET /ingestion/status` reports every configured adapter and honours
  `LIVE_ADAPTER_ENABLED` (Invariant 7).
- **Scripts**: `scripts/run_pattern_detection.py`, `scripts/reset_graph.py`
  (dataset-scoped, dry-run by default), `scripts/check_contract_drift.py` (H5).
- **Docs**: `docs/DEMO_RUNBOOK.md` — install, seed, run, demo narrative, tests.

## What was fixed

- Graph write layer and every entity lookup now restrict to the eight
  CanonicalEntity labels (`entity_label_filter` in `app/graph/schema.py`);
  `write_entity` persists `entity_type`; `graph_guard()` in
  `app/graph/connection.py` turns an unreachable Neo4j into
  `graph_unavailable` (503) instead of a 500.
- Extraction: police-report `persons_of_interest` (including nested
  `known_associates` and per-person `company`), organisation names found in free
  text (trimmed of a leading person name or role word), corporate vehicle owners
  classified as Organizations, and social-media `company` fields.
- `register_exception_handlers` now translates `RequestValidationError` into the
  DOC3 §13 envelope.
- Reset paths delete orphaned `ResolutionDecision`/`Note` nodes.

## Tests

New: `tests/unit/test_d1_analytics.py` (14), `tests/unit/test_g1_case_workspace.py`
(12), `tests/unit/test_g3_cases_api.py` (15), `tests/contract/test_invariants.py`
(19, one per checkable DOC3 §15 invariant), `tests/contract/test_contract_drift.py`,
`tests/integration/test_demo_flow_neo4j.py` (7, real Neo4j end-to-end), plus a
regression test for the duplicate-edge bug.

Updated to match completed work: `tests/unit/test_app_skeleton.py` (no route may
stay a 501 stub), `tests/unit/test_error_handlers.py` and
`tests/unit/test_f4_ask_api.py` (400 + envelope instead of 422),
`tests/integration/test_h3_pipeline.py` (the dataset-property check no longer
counts `ResolutionDecision` nodes).

## How to run

```bash
cd backend && python3 -m pip install -r requirements.txt
cd .. && cp config/.env.example config/.env      # set NEO4J_URI/USER/PASSWORD
python3 scripts/seed_demo.py --clear             # 31 records → 28 entities, 28 relationships
python3 scripts/run_pattern_detection.py         # 10 findings
cd backend && uvicorn app.main:app --reload --port 8000
```

Tests:

```bash
cd backend
python3 -m pytest -q                 # 854 passed, 37 skipped (no Neo4j needed)
python3 -m pytest -q -m neo4j_live   # 33 passed against a seeded Neo4j
cd .. && python3 scripts/check_contract_drift.py
```

Dashboard: `cd frontend && npm install && npm run dev` (needs
`NEXT_PUBLIC_API_BASE_URL=http://localhost:8000/api/v1`).

## Still open (deliberately not changed)

- `POST /ask` and case summaries need a configured LLM (`LLM_PROVIDER`); with the
  default `mock` provider the narration is a stub string, and with no provider
  they return the typed `llm_unavailable` status. That is the documented
  degradation model (DOC2 §12A), not a defect.
- Re-running `seed_demo.py` without `--clear` adds a second copy of derived
  relationships/decisions, because relationship and decision IDs are freshly
  generated UUIDs (DOC3 §1.13). Use `--clear` or `scripts/reset_graph.py --yes`.
- `frontend/lib/types.ts` mirrors the backend contracts today (the drift check
  passes); it stays hand-kept, guarded by `scripts/check_contract_drift.py`.
