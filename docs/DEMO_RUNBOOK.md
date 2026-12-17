# Demo Runbook — AI-Powered Criminal Network Analysis System

Everything below runs offline against the bundled synthetic dataset. The live/public
adapter is optional and disabled by default (Contract Invariant 7), so the demo needs
no external service.

## 0. What you need

- Python 3.11+ (the suite imports `tomllib`; 3.10 needs a `tomli` shim for one test file)
- Neo4j 4.4+ or 5.x reachable at `bolt://localhost:7687`
- Node 18+ only if you want the dashboard

## 1. Install

```bash
cd backend
python3 -m pip install -r requirements.txt
cd ..
cp config/.env.example config/.env    # then edit Neo4j URI / credentials
```

## 2. Start Neo4j

Any instance works (Aura, Docker, local tarball). For a throwaway local one:

```bash
# Neo4j 4.4 community, Java 11
bin/neo4j start        # bolt://localhost:7687, http://localhost:7474
```

## 3. Seed the demo graph (the "6 sources → 1 graph" step)

```bash
python3 scripts/seed_demo.py            # add --clear for a clean graph
```

A clean run prints, in order:

```
Loaded 31 synthetic records
Extraction complete: 97 entity mentions, 28 relationship mentions
Resolution complete: 28 canonical entities, 255 decisions
Wrote 31 Evidence nodes
Wrote 28 CanonicalEntity nodes
Wrote 255 ResolutionDecision nodes
Wrote 28 Relationships; skipped 0
```

The 31 records come from seven source folders (FIR, police reports, CDR,
transactions, vehicle registry, surveillance, social media) and the 97 mentions
collapse into 28 entities — that is the alias-merging story: "Khanna Enterprises
Pvt Ltd" / "Khanna Enterprises" merge into one Organization from 10 mentions, and
"Rahul Sharma" / "R. Sharma" / "SHARMA R" / "Rahul S." into one Person from 5.

Re-seeding on top of an existing graph adds a second copy of the derived
relationships and decisions (their IDs are freshly generated UUIDs, per DOC3
§1.13). Use `--clear`, or `scripts/reset_graph.py --yes`, between runs.

## 4. Flag patterns

```bash
python3 scripts/run_pattern_detection.py --dataset synthetic_demo
```

A seeded run persists 10 findings (7 bridge-entity leads, 3 temporal-convergence
leads), each with its evidence IDs and the fixed investigative-lead disclaimer.
Re-running upserts on the DOC3 §1.8 identity key, so `finding_id`s stay stable.

## 5. Run the API

```bash
cd backend
uvicorn app.main:app --reload --port 8000
```

Endpoints are under `/api/v1` (`/docs` has the generated OpenAPI page):

| Endpoint | What it does |
|---|---|
| `GET /entities/search?q=&dataset=&entity_type=` | search resolved entities |
| `GET /entities/{id}` | entity + its resolution decisions |
| `GET /entities/{id}/relationships?dataset=&as_of=` | relationships with inline evidence |
| `GET /graph?dataset=&as_of=&entity_types=&relationship_types=` | the network snapshot |
| `GET /analytics?dataset=&as_of=&algorithms=` | degree / betweenness / pagerank / community |
| `GET /analytics/shortest-path?shortest_path_from=&shortest_path_to=` | the actual path |
| `GET /patterns?dataset=&as_of=` | persisted findings |
| `GET /evidence?entity_id=\|relationship_id=\|finding_id=\|decision_id=` | the evidence chain |
| `POST /ask` | natural language → Cypher → narrated answer |
| `POST /cases`, `GET /cases/{id}`, `POST /cases/{id}/entities\|relationships\|notes`, `GET /cases/{id}/summary` | case workspace |
| `POST /ingestion/run?adapter_id=`, `GET /ingestion/status` | ingestion trigger + adapter status |

`GET /ingestion/run` with `adapter_id=synthetic_v1` runs the same pipeline as
`seed_demo.py` from the API and reports how many records, entities and
relationships it wrote.

## 6. Run the dashboard (optional)

```bash
cd frontend
npm install
npm run dev      # http://localhost:3000
```

`frontend/.env.development` points at `http://localhost:8000/api/v1`; set
`NEXT_PUBLIC_USE_MOCK=true` to browse the UI without a backend.

## 7. Demo narrative (DOC1 §11 success criteria)

1. **Fragmented sources** — show `data/synthetic/` (seven folders, `README.md`
   documents every intentional alias).
2. **Alias collapsing** — `GET /entities/search?q=khanna` returns one
   Organization; `GET /entities/{id}` shows its resolution decisions and merged
   mentions.
3. **Connected graph** — `GET /graph?dataset=synthetic_demo` in the dashboard.
4. **Analytics** — `GET /analytics` (degree/betweenness/pagerank/community) and
   `GET /analytics/shortest-path` between two people.
5. **Patterns** — `GET /patterns`; each finding states why it fired and carries
   the disclaimer.
6. **Evidence** — `GET /evidence?relationship_id=…` walks `EdgeRef → SUPPORTS →
   Evidence → source record`.
7. **Time machine** — drag the timeline; every request passes `as_of` and the
   graph is rebuilt by the single DOC3 §2.4A rule.
8. **Ask the Network** — `POST /ask` with "How are Rahul Sharma and Devendra
   Khanna connected?"; the answer is a validated Cypher result, narrated, with
   evidence. With no LLM configured it returns `status: "llm_unavailable"`
   rather than inventing an answer.
9. **Case** — create a case, add the entity, the relationship and a note,
   then `GET /cases/{id}/summary` (also degrades to `llm_unavailable`).

## 8. Tests

```bash
cd backend
python3 -m pytest -q                    # unit + contract suites (no Neo4j needed)
python3 -m pytest -q -m neo4j_live      # end-to-end against a live Neo4j
cd .. && python3 scripts/check_contract_drift.py   # frontend/backend type drift
```

Expected on a clean checkout: 854 passed, 37 skipped without Neo4j; the 33
`neo4j_live` tests pass against a seeded instance.

## 9. Reset

```bash
python3 scripts/reset_graph.py            # dry run: count what would go
python3 scripts/reset_graph.py --yes      # delete synthetic_demo only
python3 scripts/reset_graph.py --yes --reseed
```

`live_public` data is never touched by any reset path.
