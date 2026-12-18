"""Static floor for Python 3.10: never import or execute the files under test."""
from __future__ import annotations

import ast
from pathlib import Path
import unittest


ROOT = Path(__file__).resolve().parents[3]
MEMBERS = {
    "datetime": {"UTC"},
    "typing": {
        "Self", "NotRequired", "Required", "Never", "assert_never",
        "TypeVarTuple", "Unpack", "override", "TypeAliasType",
    },
    "enum": {"StrEnum", "ReprEnum", "global_enum"},
    "contextlib": {"chdir"},
    "asyncio": {"TaskGroup", "timeout", "Runner"},
    "itertools": {"batched"},
    "hashlib": {"file_digest"},
}
NEW_STATEMENTS = tuple(
    cls for cls in (getattr(ast, "TryStar", None), getattr(ast, "TypeAlias", None))
    if cls is not None
)


class _Visitor(ast.NodeVisitor):
    def __init__(self, filename):
        self.filename = filename
        self.findings = []
        self.bindings = {}
        self.import_guard = False
        self.type_only = False

    def report(self, node, reason):
        self.findings.append(f"{self.filename}:{node.lineno}: {reason}")

    def qualified(self, node):
        if isinstance(node, ast.Name):
            return self.bindings.get(node.id, node.id)
        if isinstance(node, ast.Attribute):
            return f"{self.qualified(node.value)}.{node.attr}"
        return ""

    def member(self, node, module, member):
        if member in MEMBERS.get(module, ()):
            if module == "typing" and (self.type_only or self.import_guard):
                return
            self.report(node, f"{module}.{member}")

    def visit_Import(self, node):
        for a in node.names:
            top = a.name.split(".")[0]
            self.bindings[a.asname or top] = a.name if a.asname else top
            if top == "tomllib" and not self.import_guard:
                self.report(node, a.name)

    def visit_ImportFrom(self, node):
        module = "." * node.level + (node.module or "")
        if module.split(".")[0] == "tomllib" and not self.import_guard:
            self.report(node, module)
        for a in node.names:
            self.bindings[a.asname or a.name] = f"{module}.{a.name}"
            self.member(node, module, a.name)

    def visit_Attribute(self, node):
        self.member(node, self.qualified(node.value), node.attr)
        self.generic_visit(node)

    def visit_Call(self, node):
        if isinstance(node.func, ast.Attribute) and node.func.attr == "enterContext":
            self.report(node, "*.enterContext()")
        self.generic_visit(node)

    def visit_If(self, node):
        self.visit(node.test)
        previous = self.type_only
        self.type_only |= self.qualified(node.test) in {"TYPE_CHECKING", "typing.TYPE_CHECKING"}
        for stmt in node.body:
            self.visit(stmt)
        self.type_only = previous
        for stmt in node.orelse:
            self.visit(stmt)

    def catches_import_error(self, node):
        if isinstance(node, ast.Tuple):
            return any(self.catches_import_error(e) for e in node.elts)
        return self.qualified(node) in {
            "ImportError", "ModuleNotFoundError", "builtins.ImportError",
            "builtins.ModuleNotFoundError",
        }

    def visit_Try(self, node):
        previous = self.import_guard
        self.import_guard |= any(self.catches_import_error(h.type) for h in node.handlers)
        for stmt in node.body:
            self.visit(stmt)
        self.import_guard = previous
        # A try does not protect its own handlers, else or finally.
        for child in (*node.handlers, *node.orelse, *node.finalbody):
            self.visit(child)

    def visit_definition(self, node):
        if getattr(node, "type_params", None):
            self.report(node, "PEP 695 type parameters")
        previous = self.bindings
        self.bindings = previous.copy()
        self.generic_visit(node)
        self.bindings = previous
        self.bindings[node.name] = ""  # locally defined, not a stdlib module

    visit_FunctionDef = visit_definition
    visit_AsyncFunctionDef = visit_definition
    visit_ClassDef = visit_definition

    def visit_arg(self, node):
        self.generic_visit(node)
        self.bindings[node.arg] = ""

    def visit_Name(self, node):
        if isinstance(node.ctx, ast.Store):
            self.bindings[node.id] = ""

    def generic_visit(self, node):
        if isinstance(node, NEW_STATEMENTS):
            self.report(node, "except*" if isinstance(node, getattr(ast, "TryStar", ())) else "type alias statement")
        super().generic_visit(node)


def find_py311_plus_usages(source, filename):
    """Return actionable diagnostics; on older parsers newer syntax is itself an error."""
    try:
        tree = ast.parse(source, filename=filename)
    except SyntaxError as exc:
        return [f"{filename}:{exc.lineno}: syntax error: {exc.msg}"]
    visitor = _Visitor(filename)
    visitor.visit(tree)
    return visitor.findings


class Python310CompatibilityGuardTests(unittest.TestCase):
    def test_repository_python310_compatibility(self):
        findings = []
        for root in (ROOT / "src" / "pvsyst_auto", ROOT / "tests", ROOT / "scripts"):
            for path in sorted(root.rglob("*.py")):
                findings.extend(find_py311_plus_usages(
                    path.read_text(encoding="utf-8-sig"), path.relative_to(ROOT).as_posix(),
                ))
        self.assertFalse(findings, "\n" + "\n".join(findings))

    def test_incompatible_imports_and_attributes(self):
        for module, members in MEMBERS.items():
            for member in sorted(members):
                for source in (f"from {module} import {member} as x",
                               f"import {module} as m\nx = m.{member}"):
                    with self.subTest(source=source):
                        self.assertIn(f"{module}.{member}", find_py311_plus_usages(source, "a.py")[0])
        for source in ("self.enterContext(cm)", "import tomllib as t", "from tomllib import loads"):
            with self.subTest(source=source):
                self.assertTrue(find_py311_plus_usages(source, "a.py"))

    def test_regression_examples(self):
        # Independent of MEMBERS: deleting a rule must not also delete its test.
        source = """
import datetime, hashlib, typing, itertools
import tomllib
from enum import StrEnum
utc = datetime.UTC
self.enterContext(cm)
digest = hashlib.file_digest(stream, "sha256")
annotation = typing.Self
pairs = itertools.batched(values, 2)
"""
        self.assertEqual(find_py311_plus_usages(source, "ex.py"), [
            "ex.py:3: tomllib", "ex.py:4: enum.StrEnum", "ex.py:5: datetime.UTC",
            "ex.py:6: *.enterContext()", "ex.py:7: hashlib.file_digest",
            "ex.py:8: typing.Self", "ex.py:9: itertools.batched",
        ])

    def test_incompatible_syntax(self):
        for source, reason, node_type in (
            ("try:\n pass\nexcept* ValueError:\n pass", "except*", "TryStar"),
            ("type Alias = int", "type alias statement", "TypeAlias"),
            ("def f[T](): pass", "PEP 695", "TypeAlias"),
            ("async def f[T](): pass", "PEP 695", "TypeAlias"),
            ("class Box[T]: pass", "PEP 695", "TypeAlias"),
        ):
            with self.subTest(source=source):
                issues = find_py311_plus_usages(source, "a.py")
                self.assertEqual(len(issues), 1)
                self.assertIn(reason if hasattr(ast, node_type) else "syntax error", issues[0])

    def test_compatible_code(self):
        source = """
# from datetime import UTC; import tomllib
doc = 'self.enterContext(typing.Self); hashlib.file_digest; except*'
from datetime import timezone
use(timezone.utc)
try:
    import tomllib
except (ImportError, ValueError):
    import tomli as tomllib
try:
    from typing import Self
except ModuleNotFoundError:
    from typing_extensions import Self
from typing import TYPE_CHECKING as TC
if TC:
    from typing import Required
import typing as t
if t.TYPE_CHECKING:
    use(t.Never)
def harmless(datetime):
    return datetime.UTC
"""
        self.assertEqual(find_py311_plus_usages(source, "ok.py"), [])

    def test_guards_do_not_leak(self):
        source = """
if TYPE_CHECKING:
    pass
else:
    from typing import Self
try:
    import tomllib
except ImportError:
    import tomllib
else:
    import tomllib
finally:
    import tomllib
try:
    import tomllib
except ValueError:
    pass
"""
        self.assertEqual(len(find_py311_plus_usages(source, "bad.py")), 5)
