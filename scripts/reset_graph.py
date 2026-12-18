"""Reset and reseed ONLY the synthetic_demo dataset in Neo4j (DOC4 §2).

Usage:
    python scripts/reset_graph.py
    python scripts/reset_graph.py --run-patterns

Safety invariant:
    Refuses to wipe or modify 'live_public' or any dataset other than
    'synthetic_demo'.
"""

from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path
from typing import List, Optional

SCRIPT_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCRIPT_DIR.parent
BACKEND_DIR = REPO_ROOT / "backend"
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

import seed_demo  # noqa: E402
from app.patterns.engine import PatternDetectionEngine  # noqa: E402

logger = logging.getLogger("reset_graph")
SYNTHETIC_DATASET = "synthetic_demo"


def reset_synthetic_graph(run_patterns: bool = False) -> int:
    """Wipe synthetic_demo nodes/edges, reseed synthetic_demo, and optionally run patterns."""
    if not seed_demo.health_check():
        logger.error("Neo4j is not reachable — aborting graph reset.")
        return 1

    logger.info("Clearing existing '%s' graph data...", SYNTHETIC_DATASET)
    seed_demo._clear_synthetic_data()

    logger.info("Reseeding '%s' dataset...", SYNTHETIC_DATASET)
    seed_demo.seed(clear=False)

    if run_patterns:
        logger.info("Running pattern detection for '%s'...", SYNTHETIC_DATASET)
        findings = PatternDetectionEngine().run(dataset=SYNTHETIC_DATASET)
        logger.info("Persisted %d finding(s).", len(findings))

    logger.info("Graph reset complete for '%s'.", SYNTHETIC_DATASET)
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Wipe and reseed ONLY the synthetic_demo dataset in Neo4j.",
    )
    parser.add_argument(
        "--dataset",
        default=SYNTHETIC_DATASET,
        help="Must be 'synthetic_demo'. Passing any other value is refused.",
    )
    parser.add_argument(
        "--run-patterns",
        action="store_true",
        help="Also execute pattern detection after reseeding synthetic_demo.",
    )
    return parser


def main(argv: Optional[List[str]] = None) -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.dataset != SYNTHETIC_DATASET:
        logger.error(
            "Refusing to reset dataset %r: reset_graph.py operates on %r only.",
            args.dataset,
            SYNTHETIC_DATASET,
        )
        return 1

    try:
        return reset_synthetic_graph(run_patterns=bool(args.run_patterns))
    except Exception as exc:  # noqa: BLE001
        logger.error("Graph reset failed: %s", exc)
        return 1


if __name__ == "__main__":
    sys.exit(main())
