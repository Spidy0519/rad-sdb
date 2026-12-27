"""Enforce Section 4 module dependency boundaries automatically via AST parsing."""

from __future__ import annotations

import ast
from pathlib import Path

SRC_ROOT = Path(__file__).resolve().parents[2] / "src" / "rad_sdb"

ALLOWED_DEPS: dict[str, set[str]] = {
    "core": set(),
    "connectors": {"core"},
    "metadata": {"core", "connectors"},
    "reference_model": {"core", "metadata"},
    "storage": {"core", "metadata", "reference_model"},
    "intelligence": {"core", "metadata", "reference_model"},
    "agent": {"core", "metadata", "intelligence"},
    "sdk": {"core"},
    "apps": {"core", "connectors", "metadata", "reference_model", "storage", "intelligence", "agent", "sdk", "apps"},
}


def _imported_udb_modules(py_file: Path) -> set[str]:
    tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                parts = alias.name.split(".")
                if len(parts) >= 2 and parts[0] == "rad_sdb":
                    found.add(parts[1])
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            parts = node.module.split(".")
            if len(parts) >= 2 and parts[0] == "rad_sdb":
                found.add(parts[1])
    return found


def test_module_dependency_boundaries() -> None:
    violations: list[str] = []
    for mod_name, allowed in ALLOWED_DEPS.items():
        mod_dir = SRC_ROOT / mod_name
        if not mod_dir.is_dir():
            continue
        for py_file in mod_dir.rglob("*.py"):
            deps = _imported_udb_modules(py_file) - {mod_name}
            illegal = deps - allowed
            if illegal:
                violations.append(
                    f"{py_file.relative_to(SRC_ROOT)}: illegal imports {sorted(illegal)} "
                    f"(allowed: {sorted(allowed)})"
                )
    assert not violations, "Architecture boundary violations:\n" + "\n".join(violations)
