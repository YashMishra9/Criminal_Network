"""Unit tests for DOC4 §2 operational scripts:

- scripts/run_pattern_detection.py
- scripts/reset_graph.py
"""

from __future__ import annotations

import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

SCRIPTS_DIR = Path(__file__).resolve().parents[3] / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import reset_graph  # noqa: E402
import run_pattern_detection  # noqa: E402
from app.contracts.finding import Finding  # noqa: E402


def _make_finding(
    finding_id: str = "f-1", rule_id: str = "bridge_entity_v1"
) -> Finding:
    return Finding(
        finding_id=finding_id,
        dataset="synthetic_demo",
        rule_id=rule_id,
        rule_name="Bridge Entity",
        subject_entity_ids=["e-1"],
        subject_relationship_ids=["r-1"],
        explanation="Bridge entity connecting two communities",
        triggering_values={"betweenness": 0.015},
        evidence_ids=["ev-1"],
        detected_at="2024-02-01T00:00:00Z",
    )


class TestRunPatternDetectionScript:
    def test_main_succeeds_and_runs_engine_for_dataset(self):
        fake_engine = MagicMock()
        fake_engine.run.return_value = [_make_finding()]

        with (
            patch.object(run_pattern_detection, "health_check", return_value=True),
            patch.object(
                run_pattern_detection, "PatternDetectionEngine", return_value=fake_engine
            ),
        ):
            rc = run_pattern_detection.main(
                ["--dataset", "synthetic_demo", "--as-of", "2024-02-01T00:00:00Z"]
            )

        assert rc == 0
        fake_engine.run.assert_called_once_with(
            dataset="synthetic_demo",
            as_of="2024-02-01T00:00:00Z",
        )

    def test_main_returns_nonzero_when_neo4j_unreachable(self):
        with patch.object(run_pattern_detection, "health_check", return_value=False):
            rc = run_pattern_detection.main(["--dataset", "synthetic_demo"])

        assert rc == 1

    def test_main_rejects_invalid_as_of_value_error(self):
        fake_engine = MagicMock()
        fake_engine.run.side_effect = ValueError("invalid timestamp")

        with (
            patch.object(run_pattern_detection, "health_check", return_value=True),
            patch.object(
                run_pattern_detection, "PatternDetectionEngine", return_value=fake_engine
            ),
        ):
            rc = run_pattern_detection.main(["--as-of", "not-a-timestamp"])

        assert rc == 1

    def test_run_pattern_detection_rejects_unsupported_dataset(self):
        with pytest.raises(ValueError, match="Unsupported dataset"):
            run_pattern_detection.run_pattern_detection(dataset="other_db")


class TestResetGraphScript:
    def test_refuses_non_synthetic_dataset(self):
        with patch.object(reset_graph.seed_demo, "_clear_synthetic_data") as clear_mock:
            rc = reset_graph.main(["--dataset", "live_public"])

        assert rc == 1
        clear_mock.assert_not_called()

    def test_returns_nonzero_when_neo4j_unreachable(self):
        with (
            patch.object(reset_graph.seed_demo, "health_check", return_value=False),
            patch.object(reset_graph.seed_demo, "_clear_synthetic_data") as clear_mock,
            patch.object(reset_graph.seed_demo, "seed") as seed_mock,
        ):
            rc = reset_graph.main([])

        assert rc == 1
        clear_mock.assert_not_called()
        seed_mock.assert_not_called()

    def test_clears_and_reseeds_synthetic_demo_idempotently(self):
        fake_engine = MagicMock()
        fake_engine.run.return_value = [_make_finding()]

        with (
            patch.object(reset_graph.seed_demo, "health_check", return_value=True),
            patch.object(reset_graph.seed_demo, "_clear_synthetic_data") as clear_mock,
            patch.object(reset_graph.seed_demo, "seed") as seed_mock,
            patch.object(reset_graph, "PatternDetectionEngine", return_value=fake_engine),
        ):
            rc = reset_graph.main(["--run-patterns"])

        assert rc == 0
        clear_mock.assert_called_once()
        seed_mock.assert_called_once_with(clear=False)
        fake_engine.run.assert_called_once_with(dataset="synthetic_demo")
