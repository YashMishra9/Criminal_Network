#!/usr/bin/env python3
"""Check that TypeScript mirrors the backend's shared Pydantic contracts."""

from __future__ import annotations

import argparse
import ast
import re
import sys
from pathlib import Path
from typing import Any


ROOT = Path(__file__).resolve().parents[1]
CONTRACTS_DIR = ROOT / "backend" / "app" / "contracts"
TYPES_FILE = ROOT / "frontend" / "lib" / "types.ts"


def _split_top_level(value: str, separator: str) -> list[str]:
    parts: list[str] = []
    start = 0
    depth = 0
    quote: str | None = None
    escaped = False
    pairs = {"{": "}", "[": "]", "(": ")", "<": ">"}
    closers = {closing: opening for opening, closing in pairs.items()}
    stack: list[str] = []
    for index, character in enumerate(value):
        if quote:
            if escaped:
                escaped = False
            elif character == "\\":
                escaped = True
            elif character == quote:
                quote = None
            continue
        if character in {"'", '"', "`"}:
            quote = character
        elif character in pairs:
            stack.append(pairs[character])
        elif character in closers and stack and character == stack[-1]:
            stack.pop()
        elif character == separator and not stack:
            parts.append(value[start:index].strip())
            start = index + 1
    parts.append(value[start:].strip())
    return [part for part in parts if part]


def _matching_brace(source: str, opening: int) -> int:
    depth = 0
    quote: str | None = None
    escaped = False
    for index in range(opening, len(source)):
        character = source[index]
        if quote:
            if escaped:
                escaped = False
            elif character == "\\":
                escaped = True
            elif character == quote:
                quote = None
        elif character in {"'", '"', "`"}:
            quote = character
        elif character == "{":
            depth += 1
        elif character == "}":
            depth -= 1
            if depth == 0:
                return index
    raise ValueError("Unclosed TypeScript object or interface.")


def _typescript_declarations(source: str) -> tuple[dict[str, dict[str, str]], dict[str, str]]:
    interfaces: dict[str, dict[str, str]] = {}
    aliases: dict[str, str] = {}

    for match in re.finditer(
        r"\bexport\s+interface\s+([A-Za-z_]\w*)(?:\s+extends\s+[A-Za-z_]\w*)?\s*\{",
        source,
    ):
        opening = source.find("{", match.start())
        closing = _matching_brace(source, opening)
        body = source[opening + 1 : closing]
        fields: dict[str, str] = {}
        for field in _split_top_level(body, ";"):
            field_match = re.match(
                r"\s*([A-Za-z_]\w*)\s*(\?)?\s*:\s*(.*?)\s*$",
                field,
                re.DOTALL,
            )
            if field_match:
                field_type = field_match.group(3).strip()
                if field_match.group(2):
                    field_type = f"{field_type} | null"
                fields[field_match.group(1)] = field_type
        interfaces[match.group(1)] = fields

    for match in re.finditer(r"\bexport\s+type\s+([A-Za-z_]\w*)\s*=", source):
        start = match.end()
        depth = 0
        quote: str | None = None
        escaped = False
        end = len(source)
        for index in range(start, len(source)):
            character = source[index]
            if quote:
                if escaped:
                    escaped = False
                elif character == "\\":
                    escaped = True
                elif character == quote:
                    quote = None
            elif character in {"'", '"', "`"}:
                quote = character
            elif character in "{[(":
                depth += 1
            elif character in "}])":
                depth -= 1
            elif character == ";" and depth == 0:
                end = index
                break
        aliases[match.group(1)] = source[start:end].strip()

    return interfaces, aliases


def _python_declarations(
    contracts_dir: Path,
) -> tuple[dict[str, dict[str, ast.expr]], dict[str, ast.expr]]:
    models: dict[str, dict[str, ast.expr]] = {}
    aliases: dict[str, ast.expr] = {}
    for path in sorted(contracts_dir.glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in tree.body:
            if isinstance(node, ast.ClassDef):
                if not any(
                    isinstance(base, ast.Name) and base.id == "BaseModel"
                    for base in node.bases
                ):
                    continue
                fields = {
                    item.target.id: item.annotation
                    for item in node.body
                    if isinstance(item, ast.AnnAssign)
                    and isinstance(item.target, ast.Name)
                    and item.annotation is not None
                }
                models[node.name] = fields
            elif (
                isinstance(node, ast.Assign)
                and len(node.targets) == 1
                and isinstance(node.targets[0], ast.Name)
            ):
                aliases[node.targets[0].id] = node.value
    return models, aliases


def _contains_literal(node: ast.expr) -> bool:
    if isinstance(node, ast.Subscript):
        name = node.value.id if isinstance(node.value, ast.Name) else ""
        if name == "Literal":
            return True
        return _contains_literal(node.slice)
    if isinstance(node, ast.BinOp):
        return _contains_literal(node.left) or _contains_literal(node.right)
    if isinstance(node, (ast.Tuple, ast.List)):
        return any(_contains_literal(item) for item in node.elts)
    return False


def _canonical_python(
    node: ast.expr,
    aliases: dict[str, ast.expr],
    models: set[str],
    resolving: frozenset[str] = frozenset(),
) -> Any:
    if isinstance(node, ast.Name):
        name = node.id
        if name in aliases and name not in resolving:
            return _canonical_python(
                aliases[name], aliases, models, resolving | {name}
            )
        if name in models:
            return ("model", name)
        if name in {"str", "string"}:
            return "string"
        if name in {"int", "float"}:
            return "number"
        if name in {"bool", "boolean"}:
            return "boolean"
        if name in {"Any", "object"}:
            return "object"
        if name in {"None", "NoneType"}:
            return ("literal", None)
        return ("named", name)

    if isinstance(node, ast.Attribute):
        return _canonical_python(ast.Name(id=node.attr), aliases, models, resolving)

    if isinstance(node, ast.Constant):
        if node.value is None:
            return ("literal", None)
        if isinstance(node.value, (str, int, float, bool)):
            return ("literal", node.value)

    if isinstance(node, ast.Subscript):
        base = node.value.id if isinstance(node.value, ast.Name) else ""
        items = node.slice.elts if isinstance(node.slice, ast.Tuple) else [node.slice]
        if base in {"List", "list", "Sequence"}:
            return ("array", _canonical_python(items[0], aliases, models, resolving))
        if base in {"Optional"}:
            return _canonical_union(
                [
                    _canonical_python(items[0], aliases, models, resolving),
                    ("literal", None),
                ]
            )
        if base in {"Union"}:
            return _canonical_union(
                [
                    _canonical_python(item, aliases, models, resolving)
                    for item in items
                ]
            )
        if base == "Literal":
            return _canonical_union(
                [
                    _canonical_python(item, aliases, models, resolving)
                    for item in items
                ]
            )
        if base in {"Dict", "dict", "Mapping"}:
            return "object"

    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.BitOr):
        return _canonical_union(
            [
                _canonical_python(node.left, aliases, models, resolving),
                _canonical_python(node.right, aliases, models, resolving),
            ]
        )

    return ("unsupported-python", ast.unparse(node))


def _canonical_union(values: list[Any]) -> Any:
    unique = {repr(value): value for value in values}
    if len(unique) == 1:
        return next(iter(unique.values()))
    return ("union", tuple(sorted(unique.values(), key=repr)))


def _canonical_typescript(
    expression: str,
    aliases: dict[str, str],
    models: set[str],
    resolving: frozenset[str] = frozenset(),
) -> Any:
    value = expression.strip()
    if value.startswith("(") and value.endswith(")"):
        value = value[1:-1].strip()

    union_parts = _split_top_level(value, "|")
    if len(union_parts) > 1:
        return _canonical_union(
            [
                _canonical_typescript(part, aliases, models, resolving)
                for part in union_parts
            ]
        )

    if value.endswith("[]"):
        return (
            "array",
            _canonical_typescript(value[:-2], aliases, models, resolving),
        )

    if value.startswith("{") and value.endswith("}"):
        fields: dict[str, Any] = {}
        for field in _split_top_level(value[1:-1], ";"):
            field_match = re.match(
                r"\s*([A-Za-z_]\w*)\s*(\?)?\s*:\s*(.*?)\s*$",
                field,
                re.DOTALL,
            )
            if field_match:
                field_type = _canonical_typescript(
                    field_match.group(3), aliases, models, resolving
                )
                if field_match.group(2):
                    field_type = _canonical_union(
                        [field_type, ("literal", None)]
                    )
                fields[field_match.group(1)] = field_type
        return ("object-fields", tuple(sorted(fields.items())))

    if value.startswith('"') and value.endswith('"'):
        return ("literal", value[1:-1])
    if value.startswith("'") and value.endswith("'"):
        return ("literal", value[1:-1])
    if value == "string":
        return "string"
    if value == "number":
        return "number"
    if value == "boolean":
        return "boolean"
    if value in {"object", "Record<string, unknown>"}:
        return "object"
    if value == "null":
        return ("literal", None)
    if value in models:
        return ("model", value)
    if value in aliases and value not in resolving:
        return _canonical_typescript(
            aliases[value], aliases, models, resolving | {value}
        )
    return ("named", value)


def check_contract_drift(contracts_dir: Path, types_file: Path) -> list[str]:
    python_models, python_aliases = _python_declarations(contracts_dir)
    typescript_source = types_file.read_text(encoding="utf-8")
    typescript_models, typescript_aliases = _typescript_declarations(
        typescript_source
    )
    errors: list[str] = []

    for name in sorted(python_aliases):
        if not _contains_literal(python_aliases[name]):
            continue
        if name not in typescript_aliases:
            errors.append(f"Missing TypeScript type alias: {name}")
            continue
        python_type = _canonical_python(
            python_aliases[name], python_aliases, set(python_models)
        )
        typescript_type = _canonical_typescript(
            typescript_aliases[name],
            typescript_aliases,
            set(typescript_models),
        )
        if python_type != typescript_type:
            errors.append(
                f"Type alias {name} differs: backend={python_type!r}, "
                f"frontend={typescript_type!r}"
            )

    for name in sorted(python_models):
        if name not in typescript_models:
            errors.append(f"Missing TypeScript interface: {name}")
            continue
        python_fields = python_models[name]
        typescript_fields = typescript_models[name]
        missing = sorted(python_fields.keys() - typescript_fields.keys())
        extra = sorted(typescript_fields.keys() - python_fields.keys())
        if missing:
            errors.append(f"{name} missing frontend fields: {', '.join(missing)}")
        if extra:
            errors.append(f"{name} has extra frontend fields: {', '.join(extra)}")
        for field in sorted(python_fields.keys() & typescript_fields.keys()):
            backend_type = _canonical_python(
                python_fields[field], python_aliases, set(python_models)
            )
            frontend_type = _canonical_typescript(
                typescript_fields[field],
                typescript_aliases,
                set(typescript_models),
            )
            if backend_type != frontend_type:
                errors.append(
                    f"{name}.{field} differs: backend={backend_type!r}, "
                    f"frontend={frontend_type!r}"
                )
    return errors


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--contracts-dir", type=Path, default=CONTRACTS_DIR)
    parser.add_argument("--types-file", type=Path, default=TYPES_FILE)
    arguments = parser.parse_args(argv)

    errors = check_contract_drift(arguments.contracts_dir, arguments.types_file)
    if errors:
        print("Contract drift detected:", file=sys.stderr)
        for error in errors:
            print(f"- {error}", file=sys.stderr)
        return 1
    print("Backend Pydantic contracts match frontend TypeScript types.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
