"""H5 — the frontend/backend contract-drift check runs as part of the suite.

`scripts/check_contract_drift.py` is the CI-runnable guard DOC4 §2 asks for; this
test simply fails the suite when it reports drift.
"""

from __future__ import annotations

import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(_REPO_ROOT / "scripts"))

from check_contract_drift import check  # noqa: E402


def test_frontend_types_mirror_backend_contracts():
    report = check()

    assert not report["missing_interfaces"], (
        f"types.ts is missing interfaces: {report['missing_interfaces']}"
    )
    assert not report["drift"], f"contract drift: {report['drift']}"
    assert report["checked"], "the drift check compared nothing"
