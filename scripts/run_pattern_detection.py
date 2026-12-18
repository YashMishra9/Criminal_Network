"""Manual CLI trigger for the D2/D3/D4 Pattern Detection Engine run.

Usage (from repo root or scripts/):
    python scripts/run_pattern_detection.py
    python scripts/run_pattern_detection.py --dataset synthetic_demo
    python scripts/run_pattern_detection.py --dataset synthetic_demo --as-of 2024-02-01T00:00:00Z

Preserves DOC3 dataset isolation (Invariant 2): only 'synthetic_demo' and
'live_public' are accepted, and a single dataset is evaluated per run.
"""

from __future__ import annotations

import argparse
import logging
import sys
from collections import Counter
from pathlib import Path
from typing import List, Optional

REPO_ROOT = Path(__file__).resolve().parent.parent
BACKEND_DIR = REPO_ROOT / "backend"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.contracts.finding import Finding  # noqa: E402
from app.graph.connection import health_check  # noqa: E402
from app.patterns.engine import PatternDetectionEngine  # noqa: E402

logger = logging.getLogger("run_pattern_detection")
ALLOWED_DATASETS = ("synthetic_demo", "live_public")


def run_pattern_detection(
    dataset: str = "synthetic_demo",
    as_of: Optional[str] = None,
) -> List[Finding]:
    """Execute PatternDetectionEngine rules and persist findings for one dataset."""
    if dataset not in ALLOWED_DATASETS:
        raise ValueError(
            f"Unsupported dataset {dataset!r}. Must be one of {ALLOWED_DATASETS}."
        )
    engine = PatternDetectionEngine()
    return engine.run(dataset=dataset, as_of=as_of)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Run Track D pattern-detection rules and upsert Finding nodes.",
    )
    parser.add_argument(
        "--dataset",
        default="synthetic_demo",
        choices=ALLOWED_DATASETS,
        help="Target dataset to evaluate (default: synthetic_demo).",
    )
    parser.add_argument(
        "--as-of",
        default=None,
        help="Optional ISO-8601 UTC timestamp for temporal filtering (e.g. 2024-02-01T00:00:00Z).",
    )
    return parser


def main(argv: Optional[List[str]] = None) -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )
    parser = build_parser()
    args = parser.parse_args(argv)

    logger.info(
        "Starting pattern detection run (dataset=%s, as_of=%s)...",
        args.dataset,
        args.as_of,
    )
    if not health_check():
        logger.error("Neo4j is not reachable — aborting pattern detection run.")
        return 1

    try:
        findings = run_pattern_detection(dataset=args.dataset, as_of=args.as_of)
    except ValueError as exc:
        logger.error("Invalid pattern detection parameters: %s", exc)
        return 1
    except Exception as exc:  # noqa: BLE001
        logger.error("Pattern detection failed: %s", exc)
        return 1

    by_rule = Counter(f.rule_id for f in findings)
    logger.info(
        "Pattern detection complete: %d finding(s) persisted (%s).",
        len(findings),
        dict(by_rule),
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
