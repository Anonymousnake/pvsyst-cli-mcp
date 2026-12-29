"""Static guard for syntax and standard-library APIs unavailable on Python 3.10."""

import ast
from pathlib import Path
import unittest


ROOT = Path(__file__).resolve().parents[3]
SCAN_ROOTS = (ROOT / "src", ROOT / "scripts", ROOT / "tests")
FORBIDDEN_NAMES = frozenset(
    {"BaseExceptionGroup", "ExceptionGroup", "Self", "StrEnum", "TaskGroup", "TypeAliasType", "batched", "sumprod"}
)
FORBIDDEN_ATTRIBUTES = frozenset({"UTC", "Self", "StrEnum", "TaskGroup", "TypeAliasType", "batched", "sumprod"})


def _import_findings(relative: str, node: ast.Import | ast.ImportFrom) -> tuple[str, ...]:
    findings = []
    if isinstance(node, ast.Import):
        for alias in node.names:
            if alias.name == "tomllib":
                findings.append(f"{relative}:{node.lineno}: tomllib import")
    else:
        module = node.module or ""
        for alias in node.names:
            imported = alias.name
            if module == "datetime" and imported == "UTC":
                findings.append(f"{relative}:{node.lineno}: datetime.UTC import")
            elif module == "tomllib":
                findings.append(f"{relative}:{node.lineno}: tomllib import")
            elif module in {"typing", "enum", "itertools", "asyncio", "math"} and imported in FORBIDDEN_NAMES:
                findings.append(f"{relative}:{node.lineno}: {module}.{imported} import")
    return tuple(findings)


def _node_findings(relative: str, node: ast.AST) -> tuple[str, ...]:
    if isinstance(node, (ast.Import, ast.ImportFrom)):
        return _import_findings(relative, node)
    if isinstance(node, ast.Attribute) and node.attr in FORBIDDEN_ATTRIBUTES:
        return (f"{relative}:{node.lineno}: .{node.attr} attribute",)
    if isinstance(node, ast.Name) and node.id in FORBIDDEN_NAMES and isinstance(node.ctx, ast.Load):
        return (f"{relative}:{node.lineno}: {node.id} symbol",)
    if node.__class__.__name__ == "TryStar":
        return (f"{relative}:{node.lineno}: except* syntax",)
    if isinstance(node, ast.Attribute) and node.attr in {"enterContext", "enterClassContext"}:
        return (f"{relative}:{node.lineno}: unittest.{node.attr} API",)
    return ()


def _findings(path: Path) -> tuple[str, ...]:
    relative = path.relative_to(ROOT).as_posix()
    tree = ast.parse(path.read_text(encoding="utf-8-sig"), filename=relative, feature_version=(3, 10))
    guarded = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Try) or len(node.body) != 1:
            continue
        for handler in node.handlers:
            if not isinstance(handler.type, ast.Name) or handler.type.id != "ModuleNotFoundError":
                continue
            if len(handler.body) == 1 and ast.unparse(handler.body[0]) == "import tomli as tomllib":
                if ast.unparse(node.body[0]) == "import tomllib":
                    guarded.add(node.body[0])
    return tuple(finding for node in ast.walk(tree) if node not in guarded for finding in _node_findings(relative, node))


class Python310CompatibilityTests(unittest.TestCase):
    def test_all_sources_support_python310(self):
        findings = tuple(finding for root in SCAN_ROOTS for path in root.rglob("*.py") for finding in _findings(path))
        self.assertEqual(findings, (), "Python 3.11-only constructs: " + "; ".join(findings))
