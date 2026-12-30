"""Audit a checkout without importing the code being measured (Python 3.12).

Use --root for a fixture tree, --json for the full index and --mcp-json for
an actual tools/list result. Paths in the report are checkout-relative.
"""

from __future__ import annotations

import argparse
import ast
from collections import ChainMap, Counter, defaultdict
from dataclasses import dataclass, field
from functools import cached_property
import hashlib
import io
import json
from pathlib import Path
import re
import sys
import tokenize


ROOT = Path(__file__).resolve().parents[1]
POLICY = Path("docs/v2/guardrails-policy.json")
FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)
VERSION = re.compile(r"(?:^|_|(?<=[a-z])(?=V))(?:[vV](?:ersion)?_?\d+|\d+_\d+_\d+)")

UNPORTED = {
    "benchmark.py": "92007935f7ee1caa26ab3b0d1dbf5bebba095d15111e6dae64e49755859f63fe",
    "ci_checks.py": "22c4fd942135678f5df16d7a4fc3786261d4ed0ff66e64cc133b97592a532ed4",
    "eval_tool_routing.py": "4a32cab73b0330311759fa8536f7359ca464a842027eac5d6998f88d959b10fa",
    "live_smoke.py": "bd63256dc1ce4e73ad239fe1337a9ad8f824ff13af23f9b8d6f7f9a2a9d6a5b1",
    "pvsyst_calibration_benchmark.py": "3d29a0941f78f4eca2f058b9866a3ffb4c426d3a84eb6a89fc19f30b72eb982f",
    "release_bundle.py": "fb5a8da7eeee9d8352ff74afeddff038ebbb1c001d80dcaa96158ec65094fdcd",
    "release_origin.py": "23fde2437e7847f299302797ff2f47fa4636fcfe64adb286243e3d5f1f1cb394",
    "windows_shortpath.py": "d50893d26acfb9939b8dcec828ff0fa030eb536843207c9d9f53702d59f84f1d",
}


def load_policy(root=ROOT):
    path = Path(root) / POLICY
    return json.loads((path if path.exists() else ROOT / POLICY).read_text(encoding="utf-8"))


def dependencies(root):
    try:
        import tomllib
    except ModuleNotFoundError:
        import tomli as tomllib

    path = root / "pyproject.toml"
    if not path.exists():
        path = ROOT / "pyproject.toml"
    project = tomllib.loads(path.read_text(encoding="utf-8")).get("project", {})
    packages = list(project.get("dependencies", []))
    for group in project.get("optional-dependencies", {}).values():
        packages.extend(group)
    return {re.split(r"[^\w.-]", item.strip())[0].lower().replace("-", "_") for item in packages}


@dataclass
class Source:
    path: str
    module: str
    package: str
    area: str
    tree: ast.Module
    lines: int
    aliases: dict = field(default_factory=lambda: defaultdict(dict))
    imported: set = field(default_factory=set)
    bindings: dict = field(default_factory=lambda: defaultdict(list))
    parents: dict = field(default_factory=dict)


class Audit:
    def __init__(self, root, policy):
        self.policy = policy
        self.root = root
        self.product = Path(policy["production_root"]).name
        self.tests = policy["test_root"]
        self.sources = {}
        self.graph = {}
        self.edges = []
        self.findings = []
        self.functions = []
        self.private = []
        self.skipped = []

    @cached_property
    def dependencies(self):
        return dependencies(self.root)

    def flag(self, code, source, node, message, severity="error"):
        self.findings.append({
            "code": code, "severity": severity, "message": message,
            "path": source.path if isinstance(source, Source) else source,
            "line": node if isinstance(node, int) else node.lineno,
        })

    def index(self, sources=None):
        version = self.policy["python_ast"]
        if version != f"{sys.version_info.major}.{sys.version_info.minor}":
            raise ValueError(f"architecture gate requires Python {version}")
        production = Path(self.policy["production_root"])
        if sources is None:
            folders = (production.parent, Path(self.tests), Path("scripts"))
            sources = {path.relative_to(self.root): None for folder in folders
                       for path in (self.root / folder).rglob("*.py")}
        for relative, text in sorted(sources.items()):
            area = "product" if relative.is_relative_to(production.parent) else relative.parts[0]
            try:
                if text is None:
                    with tokenize.open(self.root / relative) as stream:
                        text = stream.read()
                self.read_source(relative, area, text)
            except (SyntaxError, UnicodeError, OSError, ValueError, RecursionError) as error:
                self.flag("parse", relative.as_posix(), getattr(error, "lineno", 1) or 1, str(error))
        if not self.sources:
            self.flag("empty", ".", 1, "no Python sources indexed")
        self.graph = {name: set() for name in self.sources}

    def read_source(self, relative, area, text):
        if relative.parent == Path("scripts") and relative.name in UNPORTED:
            if hashlib.sha256(text.encode()).hexdigest() == UNPORTED[relative.name]:
                self.skipped.append(relative.as_posix())
                return
        parts = relative.with_suffix("").parts
        if area == "product":
            parts = parts[1:]
        package = ".".join(parts[:-1])
        module = package if relative.stem == "__init__" else ".".join(parts)
        label = relative.as_posix()
        tree = ast.parse(text, filename=label, feature_version=sys.version_info[:2])
        compile(tree, label, "exec", dont_inherit=True)
        lines = text.count("\n") + int(bool(text) and not text.endswith("\n"))
        source = Source(label, module, package, area, tree, lines)
        source.parents = {child: parent for parent in ast.walk(tree) for child in ast.iter_child_nodes(parent)}
        if module in self.sources:
            self.flag("duplicate-module", source, 1, f"{module} also defined in {self.sources[module].path}")
        self.sources[module] = source
        self.measure(source, text)
        if area == "product":
            self.layout(source, relative)

    def measure(self, source, text):
        limits = self.policy["file_lines"]
        if source.lines >= limits["notice_from"]:
            level = "review" if source.lines >= limits["review_from"] else "notice"
            self.flag("file-lines", source, 1, f"{source.lines} physical lines", level)
        for line in packed_lines(source, text):
            self.flag("packed-line", source, line, "multiple statements on one physical line")
        if source.area == self.tests and VERSION.search(source.module.replace(".", "_")):
            self.flag("version-name", source, 1, "version in test module name")
        rules = self.policy["function"]
        for node in ast.walk(source.tree):
            if isinstance(node, FUNCTIONS):
                self.measure_function(source, node, rules)
            if source.area == self.tests and isinstance(node, (*FUNCTIONS[:2], ast.ClassDef)):
                if VERSION.search(node.name):
                    self.flag("version-name", source, node, f"version in test name {node.name}")

    def measure_function(self, source, node, rules):
        lines = node.end_lineno - node.lineno + 1
        decisions = sum(weight(child, rules["decisions"]) for child in ast.walk(node))
        name = getattr(node, "name", "<lambda>")
        self.functions.append({"path": source.path, "name": name, "line": node.lineno,
                               "lines": lines, "decisions": decisions})
        for metric, count in (("lines", lines), ("decisions", decisions)):
            if count > rules[f"green_max_{metric}"]:
                level = "error" if count > rules[f"max_{metric}"] else "review"
                self.flag(f"function-{metric}", source, node, f"{name}: {count} {metric}", level)

    def layout(self, source, relative):
        base = Path(self.policy["production_root"])
        if not relative.is_relative_to(base):
            self.flag("package", source, 1, f"production outside {base.as_posix()}")
            return
        package = ".".join(relative.relative_to(base).parts[:-1])
        if package and (package not in self.policy["packages"] or "." in relative.parent.name):
            self.flag("package", source, 1, f"unapproved package {package}")
        if not package and relative.stem not in self.policy["root_modules"]:
            self.flag("root-module", source, 1, f"unapproved root module {relative.stem}")
        if source.module == self.product:
            for statement in source.tree.body:
                if not docstring(statement) and getattr(statement, "module", None) != "__future__":
                    self.flag("root-init", source, statement, "root __init__ must be inert")
        rules = self.policy["private_modules"]
        if relative.match(rules["pattern"]) and relative.name not in rules["exclude"]:
            self.private.append(source)
            if package in rules["forbidden_packages"]:
                self.flag("private-forbidden", source, 1, f"no private modules in {package}")
            self.flag("private-unapproved", source, 1, "W0 private module inventory is empty")

    def private_limits(self):
        rules = self.policy["private_modules"]
        if not rules["downward_only"] or rules["allowlist"]:
            self.flag("private-growth", POLICY.as_posix(), 1, "W0 approval list is empty; cannot grow")
        counts = Counter()
        for source in self.private:
            counts[source.package] += 1
            if counts[source.package] > rules["max_per_leaf"]:
                self.flag("private-leaf", source, 1, f"too many private modules in {source.package}")
        if len(self.private) >= rules["review_from"]:
            level = "error" if len(self.private) > rules["max_total"] else "review"
            self.flag("private-total", self.private[-1], 1, f"{len(self.private)} private modules", level)


def weight(node, rules):
    if isinstance(node, ast.comprehension):
        return 1 + len(node.ifs)
    if isinstance(node, ast.BoolOp):
        return len(node.values) - 1
    if isinstance(node, ast.Compare):
        return len(node.ops) - 1
    if isinstance(node, ast.match_case):
        return 1 + int(node.guard is not None)
    return rules.get(type(node).__name__, rules["default"])


def documentation_lines(source):
    owners = (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)
    return {node.body[0].end_lineno for node in ast.walk(source.tree)
            if isinstance(node, owners) and node.body and docstring(node.body[0])}


def packed_lines(source, text):
    headers = {"if", "elif", "else", "while", "for", "try", "except", "finally", "with", "case"}
    documentation = documentation_lines(source)
    ignored = {tokenize.COMMENT, tokenize.INDENT, tokenize.DEDENT, tokenize.NL, tokenize.ENDMARKER}
    first = None
    tokens = 0
    separator = None
    depth = 0
    for token in tokenize.generate_tokens(io.StringIO(text).readline):
        if token.type in ignored:
            continue
        if token.type == tokenize.NEWLINE:
            first = separator = None
            tokens = 0
            continue
        if separator is not None:
            yield separator
            separator = None
        if first in (None, "async"):
            first = token.string
        tokens += 1
        if token.type == tokenize.OP:
            depth += int(token.string in "([{") - int(token.string in ")]}")
            if first == "case" and tokens == 2 and token.string == ":":
                first = "annotation"
            if token.string == ";" and token.start[0] in documentation:
                documentation.remove(token.start[0])
            elif token.string == ";" or (first in headers and not depth and token.string == ":"):
                separator = token.start[0]


def within(name, parent):
    return name == parent or name.startswith(parent + ".")


def absolute(name, package):
    if not name.startswith("."):
        return name
    suffix = name.lstrip(".")
    level = len(name) - len(suffix)
    parents = package.split(".")
    if not package or level > len(parents):
        return ""
    return ".".join(parents[:len(parents) - level + 1] + ([suffix] if suffix else []))


def qualified(node, aliases):
    if isinstance(node, ast.Name):
        return aliases.get(node.id, node.id)
    if isinstance(node, ast.Attribute):
        base = qualified(node.value, aliases)
        return f"{base}.{node.attr}" if base else ""
    if isinstance(node, ast.Call):
        callee = qualified(node.func, aliases)
        if callee == "getattr" and len(node.args) >= 2:
            key = node.args[1]
            attribute = key.value if isinstance(key, ast.Constant) else "?"
            return f"{qualified(node.args[0], aliases)}.{attribute}"
        if callee in LOADERS and node.args and isinstance(node.args[0], ast.Constant):
            return str(node.args[0].value)
    if isinstance(node, ast.Subscript) and isinstance(node.slice, ast.Constant):
        if node.slice.value in {"__import__", "__builtins__"}:
            return node.slice.value
        base = qualified(node.value, aliases).removesuffix(".__dict__")
        if base in {"__builtins__", "builtins", "importlib"}:
            return f"{base}.{node.slice.value}"
    return ""


def index_import(audit, source, node):
    aliases = source.aliases[scope_of(source, node)]
    for item in node.names:
        if isinstance(node, ast.Import):
            head = item.name.split(".")[0]
            name = item.asname or head
            target = item.name if item.asname else head
        else:
            base = absolute("." * node.level + (node.module or ""), source.package)
            name = item.asname or item.name
            target = f"{base}.{item.name}"
        previous = aliases.get(name)
        if previous and previous != target and previous.partition(".")[0] in LOADER_MODULES:
            audit.flag("dynamic-import", source, node, f"ambiguous loader alias {name}: {previous}, {target}")
        aliases[name] = target
        source.imported.add(target)


def index_bindings(audit, source):
    for node in source.parents:
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            index_import(audit, source, node)
        elif isinstance(node, (ast.Assign, ast.AnnAssign, ast.NamedExpr)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            for target in targets:
                if isinstance(target, ast.Name):
                    source.bindings[scope_of(source, node), target.id].append(node.value)
        elif isinstance(node, (ast.comprehension, ast.For, ast.AsyncFor)):
            if isinstance(node.target, ast.Name):
                source.bindings[scope_of(source, node), node.target.id].append(node.iter)
        elif isinstance(node, ast.arg):
            source.bindings[scope_of(source, node), node.arg].append(None)
    for (scope, name), values in source.bindings.items():
        if len(values) == 1 and values[0] is not None:
            target = qualified(values[0], visible_aliases(source, values[0]))
            if target:
                source.aliases[scope].setdefault(name, target)


def scope_of(source, node):
    while node in source.parents:
        node = source.parents[node]
        if isinstance(node, (*FUNCTIONS, ast.ClassDef)):
            return node
    return source.tree


def visible_aliases(source, node):
    scope = scope_of(source, node)
    chain = [source.aliases[scope]]
    while scope is not source.tree:
        scope = scope_of(source, scope)
        if not isinstance(scope, ast.ClassDef):
            chain.append(source.aliases[scope])
    return ChainMap(*chain)


def visible_bindings(source, node):
    scope = scope_of(source, node)
    while True:
        if (scope, node.id) in source.bindings:
            return source.bindings[scope, node.id]
        if scope is source.tree:
            return None
        scope = scope_of(source, scope)


def strings(source, node, seen=frozenset()):
    """Resolve a finite set or fail the entire expression, never drop an unknown arm."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return {node.value}
    if isinstance(node, ast.Name):
        if node.id in ("__package__", "__name__"):
            return {source.package if node.id == "__package__" else source.module}
        parts = visible_bindings(source, node)
        if node.id in seen or not parts:
            return None
        seen = seen | {node.id}
    elif isinstance(node, ast.IfExp):
        parts = (node.body, node.orelse)
    elif isinstance(node, (ast.List, ast.Tuple, ast.Set)):
        parts = node.elts
    elif isinstance(node, ast.JoinedStr):
        return concatenate(source, node.values, seen)
    elif isinstance(node, ast.FormattedValue) and (node.format_spec, node.conversion) == (None, -1):
        return strings(source, node.value, seen)
    elif isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        return concatenate(source, [node.left, node.right], seen)
    else:
        return None
    return union_strings(source, parts, seen)


def union_strings(source, parts, seen):
    result = set()
    for part in parts:
        values = strings(source, part, seen)
        if values is None:
            return None
        result.update(values)
    return result


def concatenate(source, parts, seen):
    result = {""}
    for part in parts:
        values = strings(source, part, seen)
        if values is None or len(result) * len(values) > 4096:
            return None
        result = {prefix + value for prefix in result for value in values}
    return result


def argument(call, index, key):
    if len(call.args) > index:
        return call.args[index]
    return next((item.value for item in call.keywords if item.arg == key), None)


def builtin_targets(source, node, names):
    level = argument(node, 4, "level")
    if level is not None:
        if not isinstance(level, ast.Constant) or not isinstance(level.value, int) or level.value < 0:
            return None
        names = {"." * level.value + name for name in names}
    fromlist = argument(node, 3, "fromlist")
    suffixes = strings(source, fromlist) if fromlist is not None else set()
    if suffixes is None:
        return None
    return {(absolute(name, source.package), suffix) for name in names for suffix in (suffixes or {""})}


def dynamic_targets(source, node, mechanism):
    keyword = "mod_name" if mechanism == "runpy.run_module" else "name"
    names = strings(source, argument(node, 0, keyword))
    if not names or any(item.arg is None for item in node.keywords):
        return None
    if mechanism in {"__import__", "builtins.__import__", "__builtins__.__import__", "importlib.__import__"}:
        return builtin_targets(source, node, names)
    packages = {source.package}
    if any(name.startswith(".") for name in names):
        packages = strings(source, argument(node, 1, "package"))
    if not packages:
        return None
    return {(absolute(name, package), "") for name in names for package in packages}


LOADERS = {"__import__", "builtins.__import__", "__builtins__.__import__", "importlib.import_module",
           "importlib.__import__", "runpy.run_module", "importlib.util.find_spec"}
LOADER_MODULES = {"builtins", "importlib", "runpy"}
OPAQUE = {
    "exec", "eval", "builtins.exec", "builtins.eval", "runpy.run_path",
    "importlib.util.spec_from_file_location", "importlib.util.module_from_spec",
    "importlib.machinery.SourceFileLoader", "importlib.?", "builtins.?", "pkgutil.resolve_name",
    "importlib.machinery.SourcelessFileLoader", "importlib.machinery.ExtensionFileLoader",
}


def loader_type_check(source, node, parent, mechanism):
    if not mechanism.startswith("importlib.machinery.") or not isinstance(parent, ast.Call):
        return False
    if len(parent.args) != 2 or parent.args[1] is not node:
        return False
    target = qualified(parent.func, visible_aliases(source, parent))
    return target == "isinstance" or (source.area == "tests" and target == "self.assertIsInstance")


def check_loader_escape(audit, source, node, parent):
    if not isinstance(node, (ast.Name, ast.Attribute, ast.Call, ast.Subscript)):
        return
    if isinstance(node, ast.Name) and not isinstance(node.ctx, ast.Load):
        return
    if isinstance(parent, ast.Call) and parent.func is node:
        return
    aliases = visible_aliases(source, node)
    mechanism = qualified(node, aliases)
    if mechanism not in LOADERS and mechanism not in OPAQUE:
        return
    if loader_type_check(source, node, parent, mechanism):
        return
    if isinstance(parent, (ast.Assign, ast.AnnAssign)):
        targets = parent.targets if isinstance(parent, ast.Assign) else [parent.target]
        if all(qualified(target, aliases) == mechanism for target in targets):
            return
    audit.flag("dynamic-import", source, node, f"untracked reference to {mechanism}")


def imports(audit, source):
    index_bindings(audit, source)
    for node, parent in source.parents.items():
        check_loader_escape(audit, source, node, parent)
        if isinstance(node, ast.Import):
            for item in node.names:
                yield node, item.name, ""
        elif isinstance(node, ast.ImportFrom):
            base = absolute("." * node.level + (node.module or ""), source.package)
            for item in node.names:
                if item.name == "*" and base in LOADER_MODULES:
                    audit.flag("dynamic-import", source, node, f"cannot track wildcard loaders from {base}")
                yield node, base, item.name
        elif isinstance(node, ast.Call):
            mechanism = qualified(node.func, visible_aliases(source, node))
            if mechanism in LOADERS:
                targets = dynamic_targets(source, node, mechanism)
                if targets:
                    for base, symbol in sorted(targets):
                        yield node, base, symbol
                    continue
            elif mechanism not in OPAQUE and not mechanism.endswith((".exec_module", ".load_module")):
                continue
            audit.flag("dynamic-import", source, node, f"cannot enumerate imports via {mechanism}")


def resolve_target(audit, source, base, symbol):
    candidate = f"{base}.{symbol}" if symbol and symbol != "*" else base
    if candidate in audit.sources:
        return candidate
    if base == audit.product or base == audit.tests:
        return candidate
    if base.startswith(audit.product + "."):
        suffix = candidate.removeprefix(audit.product + ".")
        if suffix in audit.policy["allowed_imports"] or suffix == "delivery.integrity":
            return candidate
        if symbol.startswith("_") and base.removeprefix(audit.product + ".") in audit.policy["packages"]:
            return candidate
    if source.area != "product" and "." not in base:
        for prefix in (source.package, source.area):
            if f"{prefix}.{base}" in audit.sources:
                return f"{prefix}.{base}"
    return base


def owner(audit, module):
    short = module.removeprefix(audit.product + ".")
    return max((key for key in audit.policy["allowed_imports"] if within(short, key)),
               key=len, default="__init__" if module == audit.product else short)


def project_edge(audit, source, node, target):
    graph = audit.policy["graph"]
    name = target.removeprefix(audit.product + ".")
    boundary = owner(audit, source.module)
    if within(name, graph["compiled_module"]):
        if boundary != graph["compiled_importer"] or name != graph["compiled_module"]:
            audit.flag("compiled-import", source, node, f"{target} is reserved for {graph['compiled_importer']}")
        return
    leaf, _, stem = target.rpartition(".")
    if stem.startswith("_") and stem not in {"__init__", "__main__"} and source.package != leaf:
        audit.flag("private-import", source, node, f"cross-package private import {target}")
    if source.area != "product":
        return
    if within(name, "extensions") and boundary not in ["extensions", *graph["composition_roots"]]:
        audit.flag("core-extension", source, node, f"only bootstrap may wire {target}")
    allowed = audit.policy["allowed_imports"].get(boundary, [])
    if boundary == owner(audit, target) and boundary in audit.policy["packages"]:
        return
    if not any(within(name, prefix) for prefix in allowed):
        audit.flag("import-dag", source, node, f"{boundary} may not import {target}")


def fixture_module(audit, target):
    if not within(target, audit.policy["tests"]["support_package"]):
        return False
    peer = audit.sources.get(target)
    if peer is None:
        return True
    for item in peer.parents:
        if isinstance(item, FUNCTIONS[:2]) and item.name.startswith("test_"):
            if isinstance(peer.parents[item], (ast.Module, ast.ClassDef)):
                return False
    return True


def check_import(audit, source, node, target):
    head = target.partition(".")[0]
    dynamic = isinstance(node, ast.Call)
    compiled = audit.policy["graph"]["compiled_module"]
    if not head:
        audit.flag("dynamic-import" if dynamic else "relative-import", source, node, "invalid module path")
        return
    if head in {audit.product, compiled}:
        project_edge(audit, source, node, target)
    elif head == audit.tests or head == "scripts":
        if source.area == "product":
            audit.flag("import-dag", source, node, f"production may not import {target}")
        if head == audit.tests and not fixture_module(audit, target):
            audit.flag("test-import", source, node, f"use tests.support instead of {target}")
    elif head not in sys.stdlib_module_names:
        if owner(audit, source.module) in audit.policy["stdlib_only"]:
            audit.flag("stdlib-only", source, node, f"non-stdlib import {target}")
        if head not in audit.dependencies:
            audit.flag("dependency", source, node, f"undeclared dependency {target}")
    if target in audit.sources:
        audit.graph[source.module].add(target)
    elif dynamic and head in {audit.product, audit.tests, "scripts"} and target != f"{audit.product}.{compiled}":
        audit.flag("dynamic-import", source, node, f"unresolved internal target {target}")
    audit.edges.append({"source": source.module, "target": target, "line": node.lineno, "dynamic": dynamic})


def components(graph, incoming):
    """Iterative Kosaraju traversal, including self-loops and disconnected vertices."""
    visited = set()
    order = []
    for start in graph:
        if start in visited:
            continue
        visited.add(start)
        stack = [(start, iter(graph[start]))]
        while stack:
            vertex, edges = stack[-1]
            child = next(edges, None)
            if child is None:
                order.append(vertex)
                stack.pop()
            elif child not in visited:
                visited.add(child)
                stack.append((child, iter(graph[child])))
    while order:
        start = order.pop()
        if start not in visited:
            continue
        group = set()
        pending = [start]
        while pending:
            vertex = pending.pop()
            if vertex in visited:
                visited.remove(vertex)
                group.add(vertex)
                pending.extend(incoming[vertex])
        if len(group) > 1 or start in graph[start]:
            yield sorted(group)


def cyclic_components(audit, incoming):
    cycles = sorted(components(audit.graph, incoming))
    for cycle in cycles:
        edge = next(item for item in audit.edges if item["source"] == cycle[0] and item["target"] in cycle)
        audit.flag("cycle", audit.sources[cycle[0]], edge["line"], "cyclic SCC: " + ", ".join(cycle))
    return cycles


def graph_metrics(audit):
    rules = audit.policy["graph"]
    incoming = defaultdict(set)
    for name, targets in audit.graph.items():
        for target in targets:
            incoming[target].add(name)
    cycles = cyclic_components(audit, incoming)
    metrics = {}
    for name, source in audit.sources.items():
        outgoing = len(audit.graph[name])
        callers = {item for item in incoming[name] if audit.sources[item].area == source.area}
        metrics[name] = {"fan_in": len(callers), "fan_out": outgoing}
        if outgoing > rules["fan_out_notice_above"]:
            root = owner(audit, name) in rules["composition_roots"]
            level = "error" if not root and outgoing > rules["max_fan_out_non_root"] else "notice"
            audit.flag("fan-out", source, 1, f"{outgoing} distinct internal imports", level)
        if len(callers) > rules["fan_in_review_above"]:
            level = "critical" if len(callers) > rules["fan_in_critical_above"] else "review"
            audit.flag("fan-in", source, 1, f"{len(callers)} distinct importers", level)
        if len(callers) == 1 and rules["report_single_importer"]:
            audit.flag("single-importer", source, 1, f"only imported by {next(iter(callers))}", "notice")
            check_reexport(audit, source, audit.sources[next(iter(callers))])
    return {"modules": metrics, "cycles": cycles, "imports": audit.edges}


def docstring(node):
    return isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant) and isinstance(node.value.value, str)


def alias_references(source):
    used = {target for mapping in source.aliases.values() for target in mapping.values()}
    for node in source.parents:
        if isinstance(node, ast.Attribute):
            used.add(qualified(node, visible_aliases(source, node)))
    return used


def check_reexport(audit, source, caller):
    if source is caller or source.module == source.package or len(audit.graph[source.module]) != 1:
        return
    if source.module in audit.policy["anti_gaming"]["forwarding_allowlist"]:
        return
    imports_only = []
    for statement in source.tree.body:
        if docstring(statement) or isinstance(statement, ast.Pass):
            continue
        if isinstance(statement, ast.Assign) and all(getattr(target, "id", None) == "__all__"
                                                      for target in statement.targets):
            continue
        if not isinstance(statement, (ast.Import, ast.ImportFrom)):
            return
        imports_only.append(statement)
    exports = {f"{source.module}.{name}" for name in source.aliases[source.tree]}
    if exports.intersection(alias_references(caller)):
        audit.flag("forwarding", source, imports_only[0], "single-importer module only forwards imports")


def forwarded_expression(node):
    if isinstance(node, ast.Lambda):
        return node.body
    statements = [item for item in node.body if not docstring(item)]
    match statements:
        case [ast.Return(value=value) | ast.Expr(value=value)]:
            return value
        case [ast.Assign(targets=[ast.Name(id=target)], value=value), ast.Return(value=ast.Name(id=name))]:
            if target == name:
                return value
    return None


def passthrough(node):
    value = forwarded_expression(node)
    if isinstance(value, (ast.Await, ast.YieldFrom)):
        value = value.value
    if not isinstance(value, ast.Call):
        return None
    args = node.args
    params = [*args.posonlyargs, *args.args, *args.kwonlyargs, args.vararg, args.kwarg]
    required = {item.arg for item in params if item and item.arg not in {"self", "cls"}}
    passed = [*value.args, *(item.value for item in value.keywords)]
    passed = [item.value if isinstance(item, ast.Starred) else item for item in passed]
    if all(isinstance(item, ast.Name) for item in passed) and {item.id for item in passed} == required:
        return value
    return None


def function_name(source, node):
    if not isinstance(node, ast.Lambda):
        return node.name
    parent = source.parents[node]
    if isinstance(parent, ast.Assign) and isinstance(parent.targets[0], ast.Name):
        return parent.targets[0].id
    if isinstance(parent, ast.AnnAssign) and isinstance(parent.target, ast.Name):
        return parent.target.id
    return f"<lambda:{node.lineno}>"


def call_sites(source):
    stack = [(source.tree, source.module, "")]
    while stack:
        node, scope, class_name = stack.pop()
        if isinstance(node, ast.ClassDef):
            scope = class_name = f"{scope}.{node.name}"
        elif isinstance(node, FUNCTIONS):
            scope = f"{scope}.{function_name(source, node)}"
            yield scope, node, passthrough(node)
        elif isinstance(node, ast.Call):
            aliases = visible_aliases(source, node)
            name = qualified(node.func, aliases)
            if name.startswith(("self.", "cls.")):
                name = class_name + "." + name.partition(".")[2]
            elif isinstance(node.func, ast.Name) and node.func.id not in aliases:
                name = f"{source.module}.{name}"
            yield scope, node, name
        for child in ast.iter_child_nodes(node):
            stack.append((child, scope, class_name))


def check_forwarding(audit):
    callers = defaultdict(set)
    wrappers = {}
    for source in audit.sources.values():
        for scope, node, target in call_sites(source):
            if isinstance(node, ast.Call):
                callers[target, source.area].add(scope)
            elif target is not None:
                wrappers[scope] = source, node, target
    for name, (source, node, target) in wrappers.items():
        if name in audit.policy["anti_gaming"]["forwarding_allowlist"]:
            continue
        users = callers[name, source.area] - {name}
        parent, _, short = name.rpartition(".")
        if parent != source.module:
            users.update(item for item in callers[f"{source.module}.{short}", source.area] if within(item, parent))
        if len(users) == 1:
            audit.flag("forwarding", source, node,
                       f"{next(iter(users))} -> {name} -> {ast.unparse(target.func)} only forwards arguments")


DISPATCH = re.compile(r"(?:^|_)(?:dispatch\w*|handlers?|routes?|routing|registry|commands?|actions?)(?:_|$)", re.I)


def dict_arguments(value):
    for arg in value.args:
        if isinstance(arg, ast.Dict):
            yield from entries(arg)
        elif isinstance(arg, (ast.Tuple, ast.List)):
            for pair in arg.elts:
                if isinstance(pair, (ast.Tuple, ast.List)) and len(pair.elts) == 2:
                    yield tuple(pair.elts)
                else:
                    yield None, pair
        else:
            yield None, arg
    for item in value.keywords:
        yield ast.Constant(item.arg) if item.arg else None, item.value


def entries(value):
    if isinstance(value, ast.Dict):
        for key, item in zip(value.keys, value.values):
            if key is None and isinstance(item, ast.Dict):
                yield from entries(item)
            else:
                yield key, item
    elif isinstance(value, ast.Call) and qualified(value.func, {}) == "dict":
        yield from dict_arguments(value)
    elif isinstance(value, ast.BinOp) and isinstance(value.op, ast.BitOr):
        for operand in (value.left, value.right):
            if isinstance(operand, (ast.Dict, ast.BinOp)):
                yield from entries(operand)
            else:
                yield None, operand
    elif isinstance(value, ast.DictComp):
        yield None, value.value


def mapping_writes(node):
    if isinstance(node, (ast.Assign, ast.AnnAssign)):
        target = node.targets[0] if isinstance(node, ast.Assign) else node.target
        if isinstance(target, ast.Subscript):
            return qualified(target.value, {}), [(target.slice, node.value)]
        return qualified(target, {}), list(entries(node.value))
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "update":
        return qualified(node.func.value, {}), list(dict_arguments(node))
    if isinstance(node, ast.AugAssign) and isinstance(node.op, ast.BitOr):
        return qualified(node.target, {}), list(entries(node.value)) or [(None, node.value)]
    return "", []


def callback(source, item, functions, possible):
    if isinstance(item, ast.Lambda):
        return True
    aliases = visible_aliases(source, item)
    if isinstance(item, ast.Call):
        return qualified(item.func, aliases) == "functools.partial"
    if not isinstance(item, (ast.Name, ast.Attribute)):
        return False
    target = qualified(item, aliases)
    if target in functions:
        return True
    if target.rpartition(".")[2].isupper():
        return False
    if isinstance(item, ast.Name) and visible_bindings(source, item) and target == item.id:
        return False
    return possible or target in source.imported


def dispatch_lookup(call):
    if isinstance(call.func, ast.Subscript):
        return call.func.value, call.func.slice
    if isinstance(call.func, ast.Call) and isinstance(call.func.func, ast.Attribute):
        if call.func.func.attr == "get" and call.func.args:
            return call.func.func.value, call.func.args[0]
    return None, None


def anonymous_mapping(node, parent):
    if not isinstance(node, (ast.Dict, ast.DictComp, ast.Call, ast.BinOp)):
        return False
    if isinstance(parent, (ast.Return, ast.Lambda, ast.keyword, ast.arguments)):
        return True
    if isinstance(parent, ast.Call) and node in parent.args:
        return not isinstance(parent.func, ast.Attribute) or parent.func.attr != "update"
    return False


def has_callbacks(source, node, pairs, functions, possible):
    if isinstance(node, ast.AnnAssign):
        if any(qualified(item, {}).split(".")[-1] == "Callable" for item in ast.walk(node.annotation)):
            return True
    return any(callback(source, item, functions, possible) for _, item in pairs)


def tables(source, rules):
    found = {}
    invoked = set()
    functions = {node.name for node in source.parents if isinstance(node, FUNCTIONS[:2])}
    for node, parent in source.parents.items():
        if isinstance(node, ast.Call) and (value := dispatch_lookup(node)[0]) is not None:
            invoked.add(qualified(value, {}))
            if pairs := list(entries(value)):
                yield f"<inline:{node.lineno}>", node, pairs
        name, pairs = mapping_writes(node)
        if not name and anonymous_mapping(node, parent):
            name = f"<inline:{node.lineno}>"
            pairs = list(entries(node))
        if name and pairs:
            key = (scope_of(source, node), name)
            found.setdefault(key, (node, []))[1].extend(pairs)
    for (_, name), (node, pairs) in found.items():
        possible = bool(DISPATCH.search(name.split(".")[-1])) or len(pairs) > rules["dispatch_warn_above"]
        if name in invoked or has_callbacks(source, node, pairs, functions, possible):
            yield name, node, pairs


def dispatch_keys(source, node):
    if isinstance(node, ast.Constant):
        return {node.value}
    if isinstance(node, (ast.List, ast.Tuple, ast.Set)):
        return None
    return strings(source, node)


def test_calls(source, test):
    pending = [test.body]
    while pending:
        node = pending.pop()
        if isinstance(node, list):
            for statement in node:
                pending.append(statement)
                if isinstance(statement, (ast.Return, ast.Raise, ast.Continue, ast.Break)):
                    break
            continue
        if not isinstance(node, ast.AST) or isinstance(node, (*FUNCTIONS, ast.ClassDef)):
            continue
        if isinstance(node, (ast.If, ast.IfExp, ast.While)):
            if isinstance(node.test, ast.Constant):
                pending.append(node.body if node.test.value else node.orelse)
                continue
            if qualified(node.test, visible_aliases(source, node)) == "typing.TYPE_CHECKING":
                pending.append(node.orelse)
                continue
        if isinstance(node, ast.Call):
            yield node
        pending.extend(value for _, value in ast.iter_fields(node) if isinstance(value, (list, ast.AST)))


def dispatch_coverage(audit):
    coverage = defaultdict(set)
    for source in audit.sources.values():
        if source.area != audit.tests or within(source.module, audit.policy["tests"]["support_package"]):
            continue
        for test, parent in source.parents.items():
            if not isinstance(test, FUNCTIONS[:2]) or not test.name.startswith("test"):
                continue
            if not isinstance(parent, (ast.Module, ast.ClassDef)):
                continue
            for call in test_calls(source, test):
                aliases = visible_aliases(source, call)
                table, key = dispatch_lookup(call)
                if table is not None:
                    coverage[qualified(table, aliases), None].update(dispatch_keys(source, key) or ())
                else:
                    consumer = qualified(call.func, aliases)
                    for index, value in enumerate(call.args):
                        coverage[consumer, index].update(dispatch_keys(source, value) or ())
                    for item in call.keywords:
                        if item.arg:
                            coverage[consumer, item.arg].update(dispatch_keys(source, item.value) or ())
    return coverage


def covered_keys(source, name, node, coverage):
    covered = set(coverage[f"{source.module}.{name}", None])
    for call in source.parents:
        if not isinstance(call, ast.Call):
            continue
        table, selector = dispatch_lookup(call)
        if call is not node and qualified(table, {}) != name:
            continue
        function = scope_of(source, call)
        if not isinstance(function, FUNCTIONS[:2]) or not isinstance(selector, ast.Name):
            continue
        consumer = f"{source.module}.{function.name}"
        args = function.args
        for index, param in enumerate([*args.posonlyargs, *args.args]):
            if selector.id == param.arg:
                covered.update(coverage[consumer, index])
        if selector.id in {param.arg for param in [*args.args, *args.kwonlyargs]}:
            covered.update(coverage[consumer, selector.id])
    return covered


def check_dispatch(audit):
    rules = audit.policy["anti_gaming"]
    coverage = dispatch_coverage(audit)
    for source in audit.sources.values():
        for name, node, pairs in tables(source, rules):
            key = f"{source.module}.{name}"
            if len(pairs) > rules["dispatch_warn_above"]:
                audit.flag("dispatch-size", source, node, f"{key}: {len(pairs)} entries", "notice")
            if len(pairs) > rules["dispatch_require_ownership_above"] and not rules["dispatch_owners"].get(key):
                audit.flag("dispatch-owner", source, node, f"{key} has no registered owner")
            seen = set()
            for entry, _ in pairs:
                resolved = dispatch_keys(source, entry)
                if not resolved or len(resolved) != 1 or seen.intersection(resolved):
                    audit.flag("dispatch-key", source, node, f"{key}: duplicate or non-enumerable key")
                seen.update(resolved or ())
            if missing := seen - covered_keys(source, name, node, coverage):
                audit.flag("dispatch-coverage", source, node, f"{key} lacks tested keys: {sorted(missing, key=repr)}")


PROSE_FIELDS = {"raw", "quote"}
REGEX_OPERATIONS = {"compile", "search", "match", "fullmatch", "findall", "finditer", "sub", "subn", "split"}
LANGUAGE = re.compile(
    r"\b(?:authori[sz](?:e[ds]?|ation)|unauthori[sz]ed|prohibit(?:s|ed|ion)?|forbid(?:s|den)?|"
    r"approve[ds]?|approval|allow(?:s|ed)?|permit(?:s|ted)?|permission|grant(?:ed)?|"
    r"deny|denied|denial|reject(?:ed)?|refuse[ds]?|revoke[ds]?|ban(?:ned)?|disallow(?:ed)?|"
    r"unsigned|draft|construct(?:ion)?|not|no|never|cannot|without|must|shall|unless)\b|"
    r"不得|禁止|未签署|草稿|仅供研究|不许|不准|不允许|授权|批准|拒绝|严禁|未经|未签字|仅供参考",
    re.ASCII | re.IGNORECASE,
)
WORD = r"(?:[A-Z]?[a-z]+|[A-Z]+)"
PHRASE = re.compile(rf"(?:{WORD}[ -])+{WORD}|[\u3400-\u9fff]{{2,}}")
DIAGNOSTIC_NAMES = {"diagnostic", "diagnostics", "diag", "issue", "message", "msg", "detail", "reason", "error"}
TEXT_METHODS = {
    "startswith", "endswith", "removeprefix", "removesuffix", "partition", "rpartition", "split", "rsplit",
    "find", "rfind", "index", "rindex", "count", "__contains__",
}


def language_pattern(value):
    """Inspect pattern text, never execute a regex from the audited checkout."""
    text = re.sub(r"\\(?:u[0-9a-fA-F]{4}|x[0-9a-fA-F]{2})", lambda match: chr(int(match[0][2:], 16)), value)
    text = text.casefold().replace("authori[sz]", "authoriz").replace("authori[zs]", "authoriz")
    return LANGUAGE.search(re.sub(r"\\[bswdaz]", " ", text))


def pattern_text(value):
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return value if isinstance(value, str) else ""


def pattern_fragments(source, pattern):
    """An unknown prefix or interpolation cannot erase the other known words."""
    for child in ast.walk(pattern):
        if isinstance(child, ast.Constant):
            yield pattern_text(child.value)
        elif isinstance(child, ast.Name):
            yield from strings(source, child) or ()


def literal_annotation(source, node):
    return (isinstance(node, ast.Subscript)
            and qualified(node.value, visible_aliases(source, node)) in {"typing.Literal", "Literal"})


def split_keywords(source, node):
    if not isinstance(node.func, ast.Attribute) or node.func.attr != "split":
        return ()
    separator = argument(node, 0, "sep")
    separators = strings(source, separator) if separator else {None}
    texts = strings(source, node.func.value)
    if not texts or not separators or "" in separators:
        return ()
    return (part for text in texts for sep in separators for part in text.split(sep))


def collection_strings(source, node):
    if isinstance(node, ast.Call):
        yield from split_keywords(source, node)
    elif isinstance(node, ast.BinOp) and isinstance(node.op, (ast.Add, ast.BitOr)):
        yield from collection_strings(source, node.left)
        yield from collection_strings(source, node.right)
    elif isinstance(node, (ast.Set, ast.List, ast.Tuple, ast.Dict)):
        # Unknown elements must not hide the other literal entries.
        for item in node.keys if isinstance(node, ast.Dict) else node.elts:
            if isinstance(item, ast.Starred):
                yield from collection_strings(source, item.value)
            elif isinstance(item, ast.Constant):
                yield pattern_text(item.value)
            else:
                yield from strings(source, item) or ()


def native_exit_tokens(node, messages):
    """Only complete collections of known native process status bytes are machine tokens."""
    return (isinstance(node, (ast.List, ast.Set, ast.Tuple))
            and all(isinstance(item, ast.Constant) and item.value in messages for item in node.elts))


def keyword_collection(source, node, parent):
    if isinstance(node, ast.Tuple) and literal_annotation(source, parent):
        return False
    keywords = set()
    for value in collection_strings(source, node):
        value = value.strip()
        if LANGUAGE.search(value) or PHRASE.fullmatch(value):
            keywords.add(value.casefold())
            if len(keywords) >= 3:
                return True
    return False


def diagnostic_text(source, node):
    if isinstance(node, ast.Call):
        if isinstance(node.func, ast.Attribute):
            return diagnostic_text(source, node.func.value)
        return qualified(node.func, {}) == "str" and node.args and diagnostic_text(source, node.args[0])
    if isinstance(node, ast.Subscript):
        return diagnostic_text(source, node.value)
    names = (qualified(node, {}), qualified(node, visible_aliases(source, node)))
    return any(name.rsplit(".", 1)[-1].casefold().rsplit("_", 1)[-1] in DIAGNOSTIC_NAMES for name in names)


def diagnostic_marker(source, node):
    return any(value == "incompatible_units" or value.startswith(("commercial:", "hard_infeasible:"))
               for value in strings(source, node) or ())


def compares_message(source, subject, value):
    # Plain codes and options such as detail == "compact" are structured data.
    return diagnostic_text(source, subject) and any(" " in s or ":" in s for s in strings(source, value) or ())


def diagnostic_call(source, node):
    name = regex_operation(source, node.func)
    if name:
        method = name.rsplit(".", 1)[-1]
        if method == "compile":
            return False
        index = 2 if method in {"sub", "subn"} else 1
        return diagnostic_text(source, argument(node, index, "string"))
    if not isinstance(node.func, ast.Attribute):
        return False
    method = node.func.attr
    if method in TEXT_METHODS:
        return diagnostic_text(source, node.func.value) or diagnostic_marker(source, argument(node, 0, "prefix"))
    if method in REGEX_OPERATIONS and method != "compile":
        # Bound pattern methods omit the pattern argument.
        index = 1 if method in {"sub", "subn"} else 0
        return diagnostic_text(source, argument(node, index, "string"))
    return False


def parses_diagnostic(source, node):
    if isinstance(node, ast.Call):
        return diagnostic_call(source, node)
    if not isinstance(node, ast.Compare):
        return False
    left = node.left
    for op, right in zip(node.ops, node.comparators):
        if isinstance(op, (ast.In, ast.NotIn)) and (diagnostic_text(source, right) or diagnostic_marker(source, left)):
            return True
        if isinstance(op, (ast.Eq, ast.NotEq)):
            if compares_message(source, left, right) or compares_message(source, right, left):
                return True
        left = right
    return False


def native_field_copy(source, node):
    """Recognize a PAN/OND scalar copied under its own key, without interpreting its value."""
    if node.attr != "raw" or not isinstance(node.value, ast.Name):
        return False
    if "pvsyst_auto.domain.NativeComponentSnapshot" not in source.imported:
        return False
    match visible_bindings(source, node.value):
        case [ast.Attribute(attr="fields") as fields]:
            loop = source.parents[fields]
        case _:
            return False
    trimmed = source.parents.get(source.parents[node])
    if not isinstance(trimmed, ast.Call) or trimmed.args or trimmed.keywords:
        return False
    field = node.value.id
    if qualified(trimmed.func, {}) != f"{field}.raw.strip":
        return False
    append = source.parents[trimmed]
    if not isinstance(loop, ast.For) or source.parents[append] not in loop.body:
        return False
    match append:
        case ast.Call(func=ast.Attribute(value=ast.Subscript(slice=ast.Call(args=[], keywords=[]) as key), attr="append"),
                      args=[value], keywords=[]):
            return value is trimmed and qualified(key.func, {}) == f"{field}.key.casefold"
    return False


def raw_field(source, node):
    if isinstance(node, ast.Attribute):
        return node.attr in PROSE_FIELDS and not native_field_copy(source, node)
    if isinstance(node, ast.MatchClass):
        return not PROSE_FIELDS.isdisjoint(node.kwd_attrs)
    if isinstance(node, ast.Subscript) and not literal_annotation(source, node):
        return isinstance(node.slice, ast.Constant) and node.slice.value in PROSE_FIELDS
    if not isinstance(node, ast.Call):
        return False
    name = qualified(node.func, visible_aliases(source, node))
    if name in {"getattr", "builtins.getattr"}:
        keys = strings(source, argument(node, 1, "name"))
        return not PROSE_FIELDS.isdisjoint(keys or ())
    if name == "operator.attrgetter":
        return any(not PROSE_FIELDS.isdisjoint(value.split("."))
                   for arg in node.args for value in strings(source, arg) or ())
    key = argument(node, 0, "key")
    return (name.endswith((".get", ".__getitem__", ".__getattribute__"))
            and isinstance(key, ast.Constant) and key.value in PROSE_FIELDS)


def regex_operation(source, node):
    name = qualified(node, visible_aliases(source, node))
    module, _, operation = name.rpartition(".")
    if module == "re" or (not module and "re.*" in source.imported):
        if operation in REGEX_OPERATIONS or operation == "?":
            return name
    return None


def escaped_regex(source, node, parent):
    if not isinstance(node, (ast.Name, ast.Attribute)) or not isinstance(node.ctx, ast.Load):
        return None
    if isinstance(parent, ast.Call) and parent.func is node:
        return None
    name = regex_operation(source, node)
    if name and isinstance(parent, (ast.Assign, ast.AnnAssign)):
        targets = parent.targets if isinstance(parent, ast.Assign) else [parent.target]
        if all(regex_operation(source, target) == name for target in targets):
            return None
    return name


class ProseGuard:
    """Use the import pass's lexical bindings for regex aliases and pattern constants."""

    def __init__(self, audit, source, strict):
        self.audit = audit
        self.source = source
        self.rules = audit.policy["prose_guards"]
        self.severity = "error" if strict or self.rules["enforce"] else "warning"
        self.module = source.module.removeprefix(audit.product + ".")
        package = self.module.partition(".")[0]
        self.downstream = package in self.rules["downstream_no_raw_prose_packages"]
        self.diagnostics = self.downstream or package in self.rules["additional_diagnostic_packages"]
        messages = self.rules["native_exit_messages"] if package == "native" else ()
        self.exit_tokens = {message.encode("ascii") for message in messages}
        self.machine = {pattern for patterns in self.rules["machine_regex_allowlist"].values() for pattern in patterns}
        self.reported = set()

    def flag(self, code, node, message):
        key = (code, node if isinstance(node, int) else node.lineno)
        if key not in self.reported:
            self.reported.add(key)
            self.audit.flag("prose-" + code, self.source, node, message, self.severity)

    def check(self):
        if self.module in self.rules["banned_modules"]:
            self.flag("banned-module", 1, f"retired prose module {self.module} is forbidden")
        for node, parent in self.source.parents.items():
            if self.rules["forbid_language_keyword_sets"] and keyword_collection(self.source, node, parent):
                if not native_exit_tokens(node, self.exit_tokens):
                    self.flag("keyword-set", node, "collection of natural-language keywords or phrases")
            if isinstance(node, ast.Call):
                self.check_call(node)
            elif isinstance(node, ast.Constant) and not isinstance(parent, ast.Expr):
                self.check_alternation(node, parent)
            if self.diagnostics and parses_diagnostic(self.source, node):
                self.flag("diagnostic", node, "diagnostic text inspection requires a typed code")
            if self.downstream:
                self.check_downstream(node, parent)

    def check_downstream(self, node, parent):
        if raw_field(self.source, node):
            self.flag("raw", node, "downstream access to raw or quote evidence")
        if name := escaped_regex(self.source, node, parent):
            self.flag("regex", node, f"cannot verify machine grammar for indirect use of {name}")

    def check_alternation(self, node, parent):
        # Also catch patterns stored or returned by helpers outside the module using re.
        value = pattern_text(node.value)
        if not re.search(r"[^\s|]\|[^\s|]", value) or not language_pattern(value):
            return
        if isinstance(parent, ast.Call) and regex_operation(self.source, parent.func):
            return
        self.flag("language-regex", node, "natural-language authorization or negation alternation")

    def check_call(self, node):
        name = regex_operation(self.source, node.func)
        if not name:
            return
        pattern = argument(node, 0, "pattern")
        values = strings(self.source, pattern)
        fragments = values or (pattern_fragments(self.source, pattern) if pattern else ())
        if any(language_pattern(value) for value in fragments):
            self.flag("language-regex", node, f"{name} interprets authorization or negation language")
        elif self.downstream and not (values and all(self.machine_pattern(value) for value in values)):
            kind = "non-allowlisted" if values else "unresolved"
            self.flag("regex", node, f"{name} has {kind} pattern, expected an explicit machine grammar")

    def machine_pattern(self, value):
        if value in self.machine:
            return True
        if value.startswith("^") and value.endswith("$"):
            return value[1:-1] in self.machine
        if value.startswith(r"\A") and value.endswith(r"\Z"):
            return value[2:-2] in self.machine
        return False


def schema_depth(value):
    if isinstance(value, dict):
        return 1 + max((schema_depth(child) for child in value.values()), default=0)
    if isinstance(value, list):
        return 1 + max((schema_depth(child) for child in value), default=0)
    return 0


def inspect_registry(result, problems):
    tools = result.get("tools") if isinstance(result, dict) else None
    names = []
    depth = 0
    if not isinstance(tools, list):
        tools = []
        problems.append(("mcp-result", "expected a tools/list result object", "error"))
    for tool in tools:
        if not isinstance(tool, dict) or not isinstance(tool.get("name"), str):
            problems.append(("mcp-tool", "missing tool name", "error"))
            continue
        names.append(tool["name"])
        for key in ("inputSchema", "outputSchema"):
            if key == "outputSchema" and key not in tool:
                continue
            if not isinstance(tool.get(key), dict):
                problems.append(("mcp-schema", f"{tool['name']}: invalid {key}", "error"))
            depth = max(depth, schema_depth(tool.get(key)))
    return names, depth, len(tools)


def evaluate_mcp(result, policy=None):
    """Measure the complete tools/list result, including metadata and both schema kinds."""
    rules = (policy or load_policy())["mcp"]
    payload = json.dumps(result, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode("utf-8")
    problems = []
    names, depth, count = inspect_registry(result, problems)
    if sorted(names) != sorted(rules["tools"]) or count > rules["max_tools"]:
        problems.append(("mcp-registry", f"expected exactly the frozen operations, got {names}", "error"))
    if len(payload) > rules["target_bytes"]:
        level = "error" if len(payload) > rules["max_bytes"] else "notice"
        problems.append(("mcp-bytes", f"tools/list: {len(payload)} UTF-8 bytes", level))
    if depth > rules["max_schema_depth"]:
        problems.append(("mcp-depth", f"schema depth {depth}", "error"))
    findings = [{"path": "tools/list", "line": 1, "code": code, "message": message, "severity": level}
                for code, message, level in problems]
    return {"tools": names, "bytes": len(payload), "schema_depth": depth, "findings": findings}


def analyze(root=ROOT, *, policy=None, mcp=None, sources=None, strict_prose=False):
    root = Path(root)
    audit = Audit(root, policy or load_policy(root))
    audit.index(sources)
    audit.private_limits()
    for source in audit.sources.values():
        for node, base, symbol in imports(audit, source):
            target = resolve_target(audit, source, base, symbol)
            check_import(audit, source, node, target)
        if source.area == "product":
            ProseGuard(audit, source, strict_prose).check()
    graph = graph_metrics(audit)
    check_forwarding(audit)
    check_dispatch(audit)
    registry = None
    if mcp is not None:
        registry = evaluate_mcp(mcp, audit.policy)
        audit.findings.extend(registry["findings"])
    audit.findings.sort(key=lambda item: (item["path"], item["line"], item["code"]))
    return {
        "schema_version": 1, "python_ast": audit.policy["python_ast"],
        "files": {source.path: source.lines for source in audit.sources.values()},
        "unported": audit.skipped, "private_modules": [source.path for source in audit.private],
        "functions": audit.functions, "graph": graph, "mcp": registry, "findings": audit.findings,
        "errors": sum(item["severity"] == "error" for item in audit.findings),
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=ROOT, help="checkout or seeded source tree")
    parser.add_argument("--json", action="store_true", help="emit all metrics and findings as JSON")
    parser.add_argument("--mcp-json", type=Path, help="complete default tools/list result JSON file")
    parser.add_argument("--strict-prose", action="store_true", help="treat prose guard warnings as errors")
    options = parser.parse_args(argv)
    try:
        result = None
        if options.mcp_json:
            result = json.loads(options.mcp_json.read_text(encoding="utf-8"))
            if result is None:
                raise ValueError("null tools/list result")
        report = analyze(options.root, mcp=result, strict_prose=options.strict_prose)
    except (OSError, ValueError, KeyError, RecursionError) as error:
        parser.error(str(error))
    if options.json:
        print(json.dumps(report, sort_keys=True))
    else:
        for item in report["findings"]:
            print(f"{item['path']}:{item['line']}: {item['severity']} {item['code']}: {item['message']}")
        print(f"{len(report['files'])} files, {len(report['functions'])} functions, "
              f"{len(report['graph']['cycles'])} cyclic SCCs, {report['errors']} errors")
    return int(bool(report["errors"]))


if __name__ == "__main__":
    sys.exit(main())
