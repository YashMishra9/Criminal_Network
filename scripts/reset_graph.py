"""scripts/reset_graph.py — dev convenience: wipe and reseed the synthetic graph.

DOC4 §2 lists this script as "wipes and reseeds the synthetic_demo dataset only".

Safety rules baked in:
  - Only `synthetic_demo` data is ever deleted. `live_public` data is never touched
    (Contract Invariant 7 — the live adapter is optional and out of the demo path).
  - Without `--yes` the script only reports what it would delete.

Usage:
    python scripts/reset_graph.py            # dry run: count what would be deleted
    python scripts/reset_graph.py --yes      # delete synthetic_demo data
    python scripts/reset_graph.py --yes --reseed   # delete, then re-run seed_demo
"""

import argparse
import logging
import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_REPO_ROOT / "backend"))
sys.path.insert(0, str(_REPO_ROOT / "scripts"))

from app.graph.connection import get_session, health_check

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)-8s %(name)s: %(message)s",
)
logger = logging.getLogger("reset_graph")

DATASET = "synthetic_demo"


def _count_synthetic_nodes() -> int:
    with get_session() as session:
        record = session.run(
            "MATCH (n {dataset: $dataset}) RETURN count(n) AS total", {"dataset": DATASET}
        ).single()
    return int(record["total"]) if record else 0


def _delete_synthetic_nodes() -> int:
    """Delete synthetic_demo nodes plus structural nodes that carry no dataset property.

    `ResolutionDecision` nodes have no `dataset` field (DOC3 §1.7) and `Note` nodes
    inherit their case's dataset (DOC3 §1.10), so both are cleaned up by reachability
    after the dataset-scoped delete — otherwise repeated seeding accumulates orphans.
    """
    with get_session() as session:
        record = session.run(
            "MATCH (n {dataset: $dataset}) DETACH DELETE n RETURN count(n) AS deleted",
            {"dataset": DATASET},
        ).single()
        deleted = int(record["deleted"]) if record else 0
        session.run(
            """
            MATCH (rd:ResolutionDecision)
            WHERE NOT EXISTS { MATCH ()-[:RESOLVED_FROM]->(rd) }
            DETACH DELETE rd
            """
        )
        session.run(
            """
            MATCH (n:Note)
            WHERE NOT EXISTS { MATCH (:Case {case_id: n.case_id}) }
            DETACH DELETE n
            """
        )
    return deleted


def main() -> int:
    parser = argparse.ArgumentParser(description="Wipe and optionally reseed synthetic_demo data.")
    parser.add_argument("--yes", action="store_true", help="actually delete (otherwise dry run)")
    parser.add_argument("--reseed", action="store_true", help="run scripts/seed_demo.py afterwards")
    args = parser.parse_args()

    if not health_check():
        logger.error("Neo4j is not reachable — aborting. Check NEO4J_URI / credentials.")
        return 1

    total = _count_synthetic_nodes()
    logger.info("%d %s nodes present (live_public data is never touched)", total, DATASET)

    if not args.yes:
        logger.info("Dry run — re-run with --yes to delete.")
        return 0

    deleted = _delete_synthetic_nodes()
    logger.info("Deleted %d %s nodes.", deleted, DATASET)

    if args.reseed:
        from seed_demo import seed

        logger.info("Reseeding …")
        seed(clear=False)
        logger.info("Reseed complete.")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
