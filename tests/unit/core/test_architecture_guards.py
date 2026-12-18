"""Static AST architecture guardrails for pvsyst_auto."""
from __future__ import annotations

import ast
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
SRC_ROOT = ROOT / "src" / "pvsyst_auto"
MAX_FILE_LINES = 900
STDLIB_NAMES = sys.stdlib_module_names | {"__future__"}


def _module_name(path: Path) -> str:
    rel = path.relative_to(ROOT / "src").with_suffix("")
    parts = list(rel.parts)
    if parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(parts)


def _is_type_checking_if(node: ast.If) -> bool:
    test = node.test
    return (
        (isinstance(test, ast.Name) and test.id == "TYPE_CHECKING")
        or (isinstance(test, ast.Attribute) and test.attr == "TYPE_CHECKING")
    )


def _is_main_if(node: ast.If) -> bool:
    test = node.test
    if not (isinstance(test, ast.Compare) and len(test.ops) == 1 and isinstance(test.ops[0], ast.Eq)):
        return False
    left, right = test.left, test.comparators[0]
    return (
        isinstance(left, ast.Name)
        and left.id == "__name__"
        and isinstance(right, ast.Constant)
        and right.value == "__main__"
    )


def _resolve_import_from(current_module: str, is_pkg: bool, node: ast.ImportFrom) -> list[str]:
    if node.level == 0:
        base = node.module or ""
    else:
        pkg_parts = current_module.split(".") if is_pkg else current_module.split(".")[:-1]
        up = node.level - 1
        prefix = pkg_parts[: len(pkg_parts) - up] if up <= len(pkg_parts) else []
        base = ".".join(prefix + ([node.module] if node.module else []))
    targets = [base] if base else []
    for alias in node.names:
        if alias.name == "*":
            continue
        candidate = f"{base}.{alias.name}" if base else alias.name
        targets.append(candidate)
    return targets


def _collect_imports(path: Path, module: str, *, include_nested: bool = False) -> list[str]:
    tree = ast.parse(path.read_text(encoding="utf-8-sig"), filename=str(path))
    is_pkg = path.name == "__init__.py"
    imports: list[str] = []

    def visit(stmts: list[ast.stmt]) -> None:
        for stmt in stmts:
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                if include_nested:
                    visit(stmt.body)
                continue
            if isinstance(stmt, ast.ClassDef):
                # Class bodies execute eagerly at import time.
                visit(stmt.body)
                continue
            if isinstance(stmt, ast.If):
                if _is_type_checking_if(stmt) or _is_main_if(stmt):
                    visit(stmt.orelse)
                    continue
                visit(stmt.body)
                visit(stmt.orelse)
                continue
            if isinstance(stmt, ast.Match):
                for case in stmt.cases:
                    visit(case.body)
                continue
            try_types = (ast.Try, getattr(ast, "TryStar", ast.Try))
            if isinstance(stmt, try_types):
                visit(stmt.body)
                for handler in stmt.handlers:
                    visit(handler.body)
                visit(stmt.orelse)
                visit(stmt.finalbody)
                continue
            if isinstance(stmt, (ast.With, ast.AsyncWith, ast.For, ast.AsyncFor, ast.While)):
                visit(stmt.body)
                if hasattr(stmt, "orelse"):
                    visit(stmt.orelse)
                continue
            if isinstance(stmt, ast.Import):
                imports.extend(alias.name for alias in stmt.names)
            elif isinstance(stmt, ast.ImportFrom):
                imports.extend(_resolve_import_from(module, is_pkg, stmt))

    visit(tree.body)
    return imports


def _strongly_connected_components(graph: dict[str, set[str]]) -> list[list[str]]:
    index = 0
    indices: dict[str, int] = {}
    lowlink: dict[str, int] = {}
    stack: list[str] = []
    on_stack: set[str] = set()
    sccs: list[list[str]] = []

    def strongconnect(node: str) -> None:
        nonlocal index
        indices[node] = lowlink[node] = index
        index += 1
        stack.append(node)
        on_stack.add(node)
        for nxt in sorted(graph.get(node, ())):
            if nxt not in indices:
                strongconnect(nxt)
                lowlink[node] = min(lowlink[node], lowlink[nxt])
            elif nxt in on_stack:
                lowlink[node] = min(lowlink[node], indices[nxt])
        if lowlink[node] == indices[node]:
            comp: list[str] = []
            while True:
                w = stack.pop()
                on_stack.remove(w)
                comp.append(w)
                if w == node:
                    break
            if len(comp) > 1 or node in graph.get(node, ()):
                sccs.append(sorted(comp))

    for node in sorted(graph):
        if node not in indices:
            strongconnect(node)
    return sccs


class ArchitectureGuardTests(unittest.TestCase):
    def test_no_module_level_circular_imports(self):
        py_files = sorted(SRC_ROOT.rglob("*.py"))
        modules = {_module_name(path): path for path in py_files}
        graph: dict[str, set[str]] = {mod: set() for mod in modules}
        for mod, path in modules.items():
            for imp in _collect_imports(path, mod, include_nested=False):
                if imp in modules:
                    graph[mod].add(imp)
                # Importing a submodule implicitly loads its parent package first.
                parts = imp.split(".")
                for cut in range(1, len(parts)):
                    parent = ".".join(parts[:cut])
                    if parent in modules and parent != mod and not mod.startswith(f"{parent}."):
                        graph[mod].add(parent)
        cycles = _strongly_connected_components(graph)
        self.assertEqual(cycles, [], f"Module-level circular imports detected: {cycles}")

    def test_pvobject_zero_domain_dependencies(self):
        pvobject_path = SRC_ROOT / "pvobject.py"
        imports = _collect_imports(pvobject_path, "pvsyst_auto.pvobject", include_nested=True)
        bad = []
        for imp in imports:
            top = imp.split(".")[0]
            if imp in ("pvsyst_auto.validation", "pvsyst_auto._accel") or imp.startswith(("pvsyst_auto.validation.", "pvsyst_auto._accel.")):
                continue
            if top not in STDLIB_NAMES:
                bad.append(imp)
        self.assertEqual(bad, [], f"pvobject.py must only import stdlib or validation: {bad}")

    def test_lower_layers_do_not_import_components(self):
        violations: list[str] = []
        for layer in ("native", "scene", "energy", "weather"):
            for path in sorted((SRC_ROOT / layer).rglob("*.py")):
                mod = _module_name(path)
                for imp in _collect_imports(path, mod, include_nested=True):
                    if imp == "pvsyst_auto.components" or imp.startswith("pvsyst_auto.components."):
                        violations.append(f"{path.relative_to(ROOT)} -> {imp}")
        self.assertEqual(violations, [], f"Lower layers must not import components: {violations}")

    def test_workflows_do_not_import_api(self):
        violations: list[str] = []
        for path in sorted((SRC_ROOT / "workflows").rglob("*.py")):
            mod = _module_name(path)
            for imp in _collect_imports(path, mod, include_nested=True):
                if imp == "pvsyst_auto.api" or imp.startswith("pvsyst_auto.api."):
                    violations.append(f"{path.relative_to(ROOT)} -> {imp}")
        self.assertEqual(violations, [], f"workflows must not import api: {violations}")

    def test_contracts_layer_purity(self):
        # These six existing validated schemas use Pydantic directly. Pin the
        # imports per module rather than granting the entire layer an exception.
        model = {"BaseModel", "ConfigDict", "Field", "StrictBool", "StrictFloat",
                 "StrictInt", "StrictStr"}
        validated = {"AfterValidator", "BaseModel", "ConfigDict", "Field", "model_validator"}
        baseline = {
            "layout": model,
            "network": model | {"AfterValidator", "model_validator"},
            "placement": validated,
            "routing": validated,
            "trials": model | {"model_validator"},
            "weather": model | {"model_validator"},
        }
        violations = []
        for path in sorted((SRC_ROOT / "contracts").rglob("*.py")):
            module = _module_name(path)
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8-sig"))):
                if isinstance(node, ast.ImportFrom):
                    base, *targets = _resolve_import_from(module, path.name == "__init__.py", node)
                    if base == "pydantic" and all(
                        a.name in baseline.get(module.removeprefix("pvsyst_auto.contracts."), set())
                        for a in node.names
                    ):
                        continue
                    # "from pvsyst_auto import validation" imports validation,
                    # not an arbitrary dependency on the root package.
                    imports = targets if base == "pvsyst_auto" and targets else [base]
                elif isinstance(node, ast.Import):
                    imports = [a.name for a in node.names]
                else:
                    continue
                for name in imports:
                    if (name.split(".")[0] not in STDLIB_NAMES
                            and name not in {"pvsyst_auto.contracts", "pvsyst_auto.validation"}
                            and not name.startswith("pvsyst_auto.contracts.")):
                        violations.append(f"{path.relative_to(ROOT)}:{node.lineno} -> {name}")
        self.assertEqual([], violations)

    def test_src_never_imports_tests_or_scripts(self):
        violations = []
        for path in sorted(SRC_ROOT.rglob("*.py")):
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8-sig"))):
                if isinstance(node, ast.Import):
                    names = [a.name for a in node.names]
                elif isinstance(node, ast.ImportFrom) and not node.level:
                    names = [node.module or ""]
                else:
                    continue
                for name in names:
                    if name.split(".")[0] in {"tests", "scripts"}:
                        violations.append(f"{path.relative_to(ROOT)}:{node.lineno} -> {name}")
        self.assertEqual([], violations)

    def test_source_files_within_line_budget(self):
        over = []
        for path in sorted(SRC_ROOT.rglob("*.py")):
            text = path.read_text(encoding="utf-8-sig")
            count = 0 if not text else len(text.rstrip("\n").split("\n"))
            if count > MAX_FILE_LINES:
                over.append((str(path.relative_to(ROOT)), count))
        self.assertEqual(over, [], f"Files exceeding {MAX_FILE_LINES} lines: {over}")


if __name__ == "__main__":
    unittest.main()
