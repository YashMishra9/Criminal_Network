"""scripts/check_contract_drift.py — H5 contract-drift check.

Fails when `frontend/lib/types.ts` stops mirroring the backend contract models
(DOC3 §1, DOC3 §12). The two sides are hand-kept in sync (DOC4 §2 "Shared
contracts note"), so this check is the guard that keeps them honest.

What it compares: for every mapped type, the set of top-level field names.
Field *types* are not compared (TypeScript and Python express them differently);
a missing or renamed field is the drift that actually breaks the UI.

Usage:
    python scripts/check_contract_drift.py           # human-readable report
    python scripts/check_contract_drift.py --json    # machine-readable
Exit code: 0 = in sync, 1 = drift found.
"""

import argparse
import json
import re
import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_REPO_ROOT / "backend"))

from app.contracts.analytics import AnalyticsResult, ShortestPathResult
from app.contracts.case import Case, EdgeRef, Note
from app.contracts.entity import CanonicalEntity
from app.contracts.evidence import Evidence
from app.contracts.finding import Finding
from app.contracts.mention import EntityMention, RelationshipMention
from app.contracts.raw_record import AdapterDescriptor
from app.contracts.relationship import Relationship
from app.contracts.resolution import ResolutionDecision

TYPES_TS = _REPO_ROOT / "frontend" / "lib" / "types.ts"

# TypeScript interface -> backend pydantic model
MAPPING = {
    "AdapterDescriptor": AdapterDescriptor,
    "EntityMention": EntityMention,
    "RelationshipMention": RelationshipMention,
    "CanonicalEntity": CanonicalEntity,
    "Relationship": Relationship,
    "Evidence": Evidence,
    "ResolutionDecision": ResolutionDecision,
    "Finding": Finding,
    "Case": Case,
    "Note": Note,
    "EdgeRef": EdgeRef,
    "AnalyticsResult": AnalyticsResult,
    "ShortestPathResult": ShortestPathResult,
}

_INTERFACE_RE = re.compile(r"^export interface (\w+)[^{]*\{", re.MULTILINE)
_FIELD_RE = re.compile(r"^  (\w+)(\?)?:", re.MULTILINE)


def _ts_interfaces(source: str) -> dict:
    """Return {interface_name: set(field_names)} for top-level TS interfaces."""
    interfaces = {}
    matches = list(_INTERFACE_RE.finditer(source))
    for index, match in enumerate(matches):
        start = match.end()
        end = matches[index + 1].start() if index + 1 < len(matches) else len(source)
        body = source[start:end]
        interfaces[match.group(1)] = {field.group(1) for field in _FIELD_RE.finditer(body)}
    return interfaces


def _model_fields(model) -> set:
    return set(model.model_fields.keys())


def check() -> dict:
    source = TYPES_TS.read_text(encoding="utf-8")
    interfaces = _ts_interfaces(source)

    report = {"checked": [], "missing_interfaces": [], "drift": []}

    for name, model in MAPPING.items():
        if name not in interfaces:
            report["missing_interfaces"].append(name)
            continue

        backend = _model_fields(model)
        frontend = interfaces[name]
        missing_in_frontend = sorted(backend - frontend)
        missing_in_backend = sorted(frontend - backend)
        report["checked"].append(name)
        if missing_in_frontend or missing_in_backend:
            report["drift"].append(
                {
                    "type": name,
                    "missing_in_frontend": missing_in_frontend,
                    "missing_in_backend": missing_in_backend,
                }
            )

    return report


def main() -> int:
    parser = argparse.ArgumentParser(description="Check frontend/backend contract drift (H5).")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()

    report = check()
    ok = not report["drift"] and not report["missing_interfaces"]

    if args.json:
        print(json.dumps({**report, "ok": ok}, indent=2))
    else:
        print(f"Checked {len(report['checked'])} shared types against {TYPES_TS.relative_to(_REPO_ROOT)}")
        for name in report["missing_interfaces"]:
            print(f"  MISSING interface in types.ts: {name}")
        for item in report["drift"]:
            print(f"  DRIFT in {item['type']}:")
            if item["missing_in_frontend"]:
                print(f"    missing in types.ts: {', '.join(item['missing_in_frontend'])}")
            if item["missing_in_backend"]:
                print(f"    not in backend contract: {', '.join(item['missing_in_backend'])}")
        print("OK — no contract drift" if ok else "FAILED — contract drift detected")

    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
