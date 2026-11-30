from __future__ import annotations

import subprocess
import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parents[3]
CHECKER = ROOT / "scripts" / "check_contract_drift.py"


def _run_checker(tmp_path: Path, contract: str, typescript: str) -> subprocess.CompletedProcess[str]:
    contracts_dir = tmp_path / "contracts"
    contracts_dir.mkdir()
    (contracts_dir / "model.py").write_text(contract, encoding="utf-8")
    types_file = tmp_path / "types.ts"
    types_file.write_text(typescript, encoding="utf-8")
    return subprocess.run(
        [
            sys.executable,
            str(CHECKER),
            "--contracts-dir",
            str(contracts_dir),
            "--types-file",
            str(types_file),
        ],
        capture_output=True,
        check=False,
        text=True,
    )


def test_current_backend_and_frontend_contracts_match() -> None:
    result = subprocess.run(
        [sys.executable, str(CHECKER)],
        capture_output=True,
        check=False,
        text=True,
    )

    assert result.returncode == 0, result.stderr


def test_checker_accepts_matching_fields_and_literal_aliases(tmp_path: Path) -> None:
    result = _run_checker(
        tmp_path,
        """
from typing import Literal, Optional
from pydantic import BaseModel

Kind = Literal["one", "two"]

class Example(BaseModel):
    id: str
    kind: Kind
    values: list[str]
    optional_value: Optional[int]
""",
        """
export type Kind = "one" | "two";
export interface Example {
  id: string;
  kind: Kind;
  values: string[];
  optional_value: number | null;
}
""",
    )

    assert result.returncode == 0, result.stderr


def test_checker_reports_missing_fields_and_type_drift(tmp_path: Path) -> None:
    result = _run_checker(
        tmp_path,
        """
from pydantic import BaseModel

class Example(BaseModel):
    id: str
    required_value: int
""",
        """
export interface Example {
  id: number;
}
""",
    )

    assert result.returncode == 1
    assert "Example missing frontend fields: required_value" in result.stderr
    assert "Example.id differs" in result.stderr


def test_checker_reports_literal_union_drift(tmp_path: Path) -> None:
    result = _run_checker(
        tmp_path,
        """
from typing import Literal
Kind = Literal["one", "two"]
""",
        """
export type Kind = "one" | "three";
""",
    )

    assert result.returncode == 1
    assert "Type alias Kind differs" in result.stderr
