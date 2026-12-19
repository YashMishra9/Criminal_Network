# H6 — Full Offline Demo Rehearsal Runbook (Sync 4)

This runbook documents the verified, reproducible procedure for rehearsing the complete **DOC1 §11** 10-point demonstration narrative with `LIVE_ADAPTER_ENABLED=false` (DOC3 Contract Invariant 7).

---

## 1. Prerequisites & Environment Variables

### Offline Core Demo (Zero External Network Dependencies)

Backend (`backend/.env` or shell environment):

```powershell
$env:LIVE_ADAPTER_ENABLED = "false"
$env:LLM_PROVIDER = "mock"           # Or "openai" / "gemini" / "anthropic" with LLM_API_KEY for live LLM narration
$env:NEO4J_URI = "bolt://localhost:7687"
$env:NEO4J_USER = "neo4j"
$env:NEO4J_PASSWORD = "your_password"
```

Frontend (`frontend/.env.local` or shell environment):

```powershell
$env:NEXT_PUBLIC_MOCK_MODE = "false" # Connect UI to FastAPI backend (use "true" only for static UI mock preview)
$env:NEXT_PUBLIC_API_BASE_URL = "http://localhost:8000/api/v1"
```

---

## 2. Database Seed, Pattern Detection & Reset Commands

Run from repository root (`D:\Criminal_Network`):

1. **Seed synthetic demo dataset cleanly (idempotent):**
   ```powershell
   python scripts/seed_demo.py --clear
   ```
2. **Execute pattern detection and upsert `Finding` nodes:**
   ```powershell
   python scripts/run_pattern_detection.py --dataset synthetic_demo
   ```
3. **Full wipe + reseed of `synthetic_demo` only (between rehearsal takes):**
   ```powershell
   python scripts/reset_graph.py --run-patterns
   ```
   > **Isolation safeguard:** `reset_graph.py` strictly operates on `synthetic_demo` and refuses any non-`synthetic_demo` dataset.

---

## 3. Starting the Application

**Terminal 1 — FastAPI Backend:**

```powershell
cd D:\Criminal_Network\backend
python -m uvicorn app.main:app --host 127.0.0.1 --port 8000 --reload
```

Verify OpenAPI docs at `http://127.0.0.1:8000/docs` or adapter status at `GET /api/v1/ingestion/status`.

**Terminal 2 — Next.js Investigation Dashboard:**

```powershell
cd D:\Criminal_Network\frontend
npm run dev
```

Open `http://localhost:3000`. Verify the header does **not** display the `MOCK MODE` badge when running against the live backend.

---

## 4. Live 10-Point Demo Walkthrough (DOC1 §11)

Follow the 10 narrative steps in order:

1. **Multiple distinct fragmented sources loaded (`GET /api/v1/ingestion/status`):**
   - Point out the 7 distinct synthetic source directories under `data/synthetic/` (FIRs, police reports, CDR call logs, financial transactions, vehicle registrations, surveillance logs, social media records) loaded into Neo4j via `SyntheticAdapter`.
   - Confirm `synthetic_demo` is enabled and `live_public` is disabled (`LIVE_ADAPTER_ENABLED=false`).

2. **Entity resolution visibly collapses alias records (`EntityPanel` / `GET /api/v1/entities/{entity_id}`):**
   - Select **Rahul Sharma** in `NetworkView` or search `"Rahul"` in `FiltersAndSearch`.
   - Inspect `EntityPanel` to show alias variants (`"Rahul Sharma"`, `"Rahul S."`, `"R. Sharma"`, `"SHARMA R"`) merged into a single `CanonicalEntity` with `resolved_from` mentions and `ResolutionDecision` provenance.

3. **Connected knowledge graph constructed (`NetworkView` / `GET /api/v1/graph?dataset=synthetic_demo`):**
   - Inspect the connected multi-modal network across people, phones, vehicles, bank accounts, locations, and organizations.
   - Apply entity-type, relationship-type, community, and pattern filters cleanly.

4. **Graph analytics identify structurally significant entities and communities (`AnalyticsPanel` & Shortest Path W2):**
   - Inspect centrality rankings (Degree, Betweenness, PageRank) and detected communities via `GET /api/v1/analytics`.
   - Select **From** and **To** entities in the **Shortest Path (W2)** bar above the graph and click **Trace Path** (`GET /api/v1/analytics/shortest-path`) to highlight the shortest connecting path in gold.

5. **Pattern detection flags investigable leads, each with a stated reason (`AnalyticsPanel` / `GET /api/v1/patterns`):**
   - Review detected `Finding` cards (`bridge_entity_v1`, `temporal_convergence_v1`, `frequency_rule_v1`, `shared_attribute_v1`).
   - Confirm every finding carries its quantitative triggering reason and the verbatim disclaimer:
     > `"This is an investigative lead, not evidence of wrongdoing."`

6. **Every relationship and flagged pattern traces to specific source evidence on demand (`EvidencePanel`):**
   - Click **View evidence** on any relationship inside `EntityPanel` (`GET /api/v1/entities/{entity_id}/relationships`) or on any `Finding` inside `AnalyticsPanel` (`GET /api/v1/evidence?finding_id=...`).
   - Inspect source file pointer, timestamp, and snippet.

7. **Timeline control replays network formation over time (`Timeline` / `as_of`):**
   - Drag the Timeline slider from earliest relationship date forward toward full current graph (`as_of=null`).
   - Confirm `NetworkView`, `AnalyticsPanel`, and `GET /api/v1/patterns` update dynamically to reflect the network as known at that timestamp.

8. **Ask-the-Network returns an actual graph path with evidence (`AskTheNetwork` / `POST /api/v1/ask`):**
   - Ask a network question (e.g., *"How are Rahul Sharma and Devendra Khanna connected?"*).
   - Confirm F1 → F2 (read-only schema-validated Cypher) → F3 (Neo4j execution + `EvidenceResolver` attachment) → Narrator returns `path.entities`, `path.relationships`, `evidence[]`, and the verbatim investigative disclaimer.
   - If the LLM is unavailable or set to offline `mock` fallback (`LLM_PROVIDER=unavailable`), confirm status reports `llm_unavailable` cleanly while graph exploration continues working.

9. **Case created, populated, and summarized (`CaseWorkspace` / `/api/v1/cases*`):**
   - Create a case (e.g., `"Operation Apex Rehearsal"`).
   - Add selected entities (`POST /api/v1/cases/{id}/entities`) and relationships (`POST /api/v1/cases/{id}/relationships` → `EdgeRef`).
   - Add an investigative note (`POST /api/v1/cases/{id}/notes`) and generate summary (`GET /api/v1/cases/{id}/summary`).

10. **Adapter design extensible to live public sources (`GET /api/v1/ingestion/status`):**
    - Show that both `synthetic_demo` and `live_public` share the `SourceAdapter` interface and `IngestionOrchestrator` pipeline, while `live_public` remains strictly isolated (`dataset="live_public"`) and non-blocking when `LIVE_ADAPTER_ENABLED=false`.

---

## 5. Pre-Demo Automated Verification

Before running a live rehearsal against Neo4j, run the automated verification suites:

```powershell
python scripts/check_contract_drift.py
cd backend; python -m pytest tests/integration/test_h6_demo_rehearsal.py -v
cd ..\frontend; npm test; npx tsc --noEmit; npm run build
```

> **Note:** End-to-end verification against a live Neo4j container additionally requires starting Neo4j and running `backend/tests/integration/test_h3_pipeline.py` with `NEO4J_INTEGRATION_TEST=true`.
