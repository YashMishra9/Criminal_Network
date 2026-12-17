"""scripts/run_pattern_detection.py — manual trigger for a pattern-detection run.

Task D4 / DOC4 §2: runs every pattern rule for one dataset/as_of scope and
upserts the resulting `Finding` nodes into the graph (DOC3 §8, Invariant 15).

Usage:
    python scripts/run_pattern_detection.py [--dataset synthetic_demo] [--as-of 2024-02-01]

Re-running on unchanged data is idempotent: findings are upserted on
`(rule_id, dataset, subject_entity_ids, subject_relationship_ids)`, so
`finding_id`s stay stable (DOC3 §1.8).
"""

import argparse
import logging
import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_REPO_ROOT / "backend"))

from app.graph.connection import health_check
from app.patterns.engine import PatternDetectionEngine

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)-8s %(name)s: %(message)s",
)
logger = logging.getLogger("run_pattern_detection")


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Run pattern detection for one dataset/as_of scope."
    )
    parser.add_argument("--dataset", default="synthetic_demo")
    parser.add_argument("--as-of", dest="as_of", default=None)
    args = parser.parse_args()

    if not health_check():
        logger.error("Neo4j is not reachable — aborting. Check NEO4J_URI / credentials.")
        return 1

    findings = PatternDetectionEngine().run(args.dataset, args.as_of)

    logger.info("%d findings persisted for %s (as_of=%s)", len(findings), args.dataset, args.as_of)
    for finding in sorted(findings, key=lambda item: (item.rule_id, item.finding_id)):
        logger.info(
            "  [%s] %s — %s",
            finding.rule_id,
            finding.finding_id,
            finding.explanation,
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
