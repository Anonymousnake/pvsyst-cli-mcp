"""Exercise the actual gate on isolated, non-executed Python source trees."""

import ast
from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
from textwrap import dedent
import unittest
from unittest.mock import patch

from scripts import arch_report
from tests.support.workspace import fixture_policy


ROOT = Path(__file__).resolve().parents[3]
PRODUCT = "src/pvsyst_auto/"


def codes(report, severity="error"):
    return {item["code"] for item in report["findings"] if item["severity"] == severity}


class SourceTree(unittest.TestCase):
    policy = arch_report.load_policy()

    def setUp(self):
        self.sources = {}

    def write(self, path, source=""):
        self.sources[Path(path)] = dedent(source).lstrip("\n")

    def checkout(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        fixture_policy(self.policy, root)
        for path, text in self.sources.items():
            target = root / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text, encoding="utf-8")
        return root

    def report(self, *, policy=None, **modules):
        for name, source in modules.items():
            self.write(PRODUCT + name.replace(".", "/") + ".py", source)
        return arch_report.analyze(policy=fixture_policy(policy or self.policy), sources=self.sources)

    def gate(self):
        output = io.StringIO()
        with redirect_stdout(output):
            status = arch_report.main(["--root", str(self.checkout()), "--json"])
        report = json.loads(output.getvalue())
        self.assertEqual(status, int(bool(report["errors"])))
        return report

    def isolated_gate(self, *args):
        root = self.checkout()
        process = subprocess.run(
            [sys.executable, "-I", "-S", str(ROOT / "scripts/arch_report.py"), "--root", str(root), "--json", *args],
            cwd=root, capture_output=True, text=True, check=False,
        )
        self.assertIn(process.returncode, (0, 1), process.stderr)
        result = json.loads(process.stdout)
        self.assertEqual(process.returncode, int(bool(result["errors"])))
        return result


class MeasurementTests(SourceTree):
    def test_exact_decision_formula(self):
        source = """
            async def count(items, stream, context):
                with context:
                    pass
                async with context:
                    pass
                if left and middle and right:
                    pass
                for item in items:
                    pass
                async for event in stream:
                    pass
                while low < mid < high <= ceiling:
                    break
                try:
                    value = first if ready else last
                except LookupError:
                    pass
                data = [item for item in items if ready for element in item if valid if complete]
                match value:
                    case 1 if ready:
                        pass
                    case _:
                        pass
        """
        result = self.report(service=source)
        self.assertEqual(result["functions"][0]["decisions"], 6 + 2 + 2 + 5 + 3)
        self.assertEqual(codes(result, "review"), {"function-decisions"})
        self.assertFalse(result["errors"])

    def test_nested_and_lambda_charged_individually_and_to_parents(self):
        source = """
            @decorator(
                configuration
            )
            def outer():
                def inner():
                    if ready:
                        return lambda value: left if value else right
                return inner() if enabled else None
        """
        result = self.report(service=source)
        self.assertCountEqual([(row["name"], row["lines"], row["decisions"]) for row in result["functions"]],
                              [("outer", 5, 3), ("inner", 3, 2), ("<lambda>", 1, 1)])
        expression = " and ".join(["flag"] * 27)
        result = self.report(service=f"def parent():\n    return lambda: {expression}\n")
        self.assertEqual(result["errors"], 2)
        self.assertEqual(codes(result), {"function-decisions"})

    def test_inclusive_span_thresholds_and_blank_lines(self):
        for size, severity in ((80, None), (81, "review"), (100, "review"), (101, "error")):
            with self.subTest(size=size):
                result = self.report(service="@decorate\ndef work():\n" + "\n" * (size - 2) + "    pass")
                self.assertEqual(result["functions"][0]["lines"], size)
                self.assertEqual([item["severity"] for item in result["findings"]], [severity] if severity else [])

    def test_inclusive_decision_thresholds(self):
        for count, severity in ((15, None), (16, "review"), (25, "review"), (26, "error")):
            with self.subTest(count=count):
                source = "async def work():\n    return " + " or ".join(["ready"] * (count + 1))
                result = self.report(service=source)
                self.assertEqual(result["functions"][0]["decisions"], count)
                self.assertEqual([item["severity"] for item in result["findings"]], [severity] if severity else [])

    def test_file_lines_never_block(self):
        for size, level in ((1200, None), (1201, "notice"), (1500, "notice"), (1501, "review"), (5000, "review")):
            with self.subTest(size=size):
                result = self.report(service="# text\n" * size)
                self.assertEqual(result["errors"], 0)
                self.assertEqual([item["severity"] for item in result["findings"]], [level] if level else [])

    def test_packed_suites_and_multiline_semicolons(self):
        source = """
            value = 'a; b'  # not a statement; nor is a trailing semicolon
            value = 1;
            if value: print(value)
            first = 1; last = 2
            total = (1 +
                     2); other = 3
            def short(): return 1
            def combined(): prepare(); return 1
        """
        result = self.report(service=source)
        self.assertEqual([item["line"] for item in result["findings"]], [3, 4, 6, 8])
        self.assertEqual(codes(result), {"packed-line"})

    def test_declaration_and_documentation_are_not_packed_executables(self):
        result = self.report(service='''
            """Example: save(); run()"""; VALUE = 1
            def value(): return VALUE
            async def poll(): return 1
            class Marker: ...
            def label(): """Documentation only."""; return 'label'
            def combined(): """Doc."""; prepare(); run()
            async def packed(): await first(); await second()
        ''')
        self.assertEqual([item["line"] for item in result["findings"]], [6, 7])
        self.assertEqual(codes(result), {"packed-line"})

    def test_soft_keyword_annotation_not_confused_with_case_suite(self):
        source = "case: str = 'one'\nmatch case:\n    case 'one': pass\n"
        result = self.report(service=source)
        self.assertEqual([item["line"] for item in result["findings"]], [3])

    def test_index_all_sources_once_including_replaced_runner_and_new_scripts(self):
        for path in ["scripts/run_tests.py", "scripts/test_tiers.py", "scripts/new.py", "scripts/arch_report.py",
                     "tests/unit/test_limit.py", PRODUCT + "service.py"]:
            self.write(path, "def oversized():\n" + "    pass\n" * 100)
        with patch.object(ast, "parse", wraps=ast.parse) as parse:
            result = arch_report.analyze(self.checkout())
        self.assertEqual(parse.call_count, 6)
        self.assertEqual(result, self.report())
        self.assertEqual(len(result["files"]), 6)
        self.assertEqual(result["errors"], 6)
        self.assertFalse(result["unported"])

    def test_cli_parse_failure_and_clean_exit_from_seeded_directory(self):
        self.assertEqual(codes(self.gate()), {"empty"})
        self.write(PRODUCT + "service.py", "pass\nif broken")
        result = self.gate()
        self.assertEqual(codes(result), {"parse", "empty"})
        finding = next(item for item in result["findings"] if item["code"] == "parse")
        self.assertEqual((finding["path"], finding["line"]), (PRODUCT + "service.py", 2))
        self.write(PRODUCT + "service.py", "raise RuntimeError('must not execute')")
        self.assertFalse(self.gate()["errors"])


class LayoutTests(SourceTree):
    def test_frozen_policy_and_approved_layout(self):
        policy = arch_report.load_policy()
        self.assertEqual(policy["python_ast"], "3.12")
        self.assertEqual(policy["private_modules"]["allowlist"], [])
        self.assertEqual(policy["anti_gaming"]["forwarding_allowlist"], [])
        self.assertEqual(policy["anti_gaming"]["dispatch_owners"], {})
        for name in ("domain", "intake", "modeling", "native", "native/kernel", "decision", "delivery",
                     "surface", "extensions"):
            self.write(PRODUCT + name + "/__init__.py")
        result = self.report(__init__="", __main__="", bootstrap="", service="", verify="")
        self.assertFalse(result["errors"])
        self.assertFalse(result["private_modules"])

    def test_unapproved_root_package_namespace_and_sibling(self):
        self.write("src/other/__init__.py")
        result = self.report(**{"legacy": "", "modeling.hidden.nested": "", "adapters.__init__": ""})
        self.assertEqual(result["errors"], 4)
        self.assertEqual(codes(result), {"root-module", "package"})

    def test_module_cannot_shadow_approved_package(self):
        result = self.report(domain="", **{"domain.__init__": ""})
        self.assertEqual(codes(result), {"root-module", "duplicate-module"})

    def test_root_initialization_cannot_hide_runtime_side_effects(self):
        result = self.report(__init__="'description'\nprint('executed')")
        self.assertEqual(codes(result), {"root-init"})
        self.assertEqual(result["findings"][0]["line"], 2)

    def test_private_leaf_forbidden_and_downward_only(self):
        result = self.report(**{"domain._data": "", "intake._data": "", "decision._one": "",
                                "decision._two": "", "native._one": "", "native.kernel._one": ""})
        self.assertEqual(len(result["private_modules"]), 6)
        self.assertEqual(codes(result), {"private-forbidden", "private-leaf", "private-unapproved"})
        self.assertEqual(result["errors"], 9)
        policy = arch_report.load_policy()
        policy["private_modules"]["allowlist"] = list(result["private_modules"])
        self.assertIn("private-growth", codes(self.report(policy=policy)))

    def test_renaming_or_aliasing_cannot_approve_private_code(self):
        for stem in ("_internal", "_renamed"):
            with self.subTest(stem=stem):
                result = self.report(**{f"decision.{stem}": "VALUE = 1",
                                        "service": f"from .decision import {stem} as public"})
                self.assertIn(PRODUCT + f"decision/{stem}.py", result["private_modules"])
                self.assertIn("private-import", codes(result))
                self.assertIn("private-unapproved", codes(result))
        policy = arch_report.load_policy()
        policy["private_modules"].update(allowlist=result["private_modules"], downward_only=False)
        result = self.report(policy=policy)
        self.assertTrue({"private-growth", "private-unapproved"} <= codes(result))

    def test_private_total_review_and_hard_ceiling_are_independent(self):
        for count in (19, 20, 25, 26):
            with self.subTest(count=count):
                result = self.report(**{f"delivery._part{index}": "" for index in range(count)})
                self.assertEqual("private-total" in codes(result, "review"), 20 <= count <= 25)
                self.assertEqual("private-total" in codes(result), count > 25)

    def test_test_names_and_support_boundary(self):
        self.write("tests/support/helpers.py")
        self.write("tests/unit/test_weather.py", "from tests.support.helpers import seed")
        self.assertFalse(self.report()["errors"])
        self.write("tests/unit/test_v080_layout.py", """
            from .test_weather import fixture
            class LayoutV2Tests:
                def test_weather_v3_regression(self):
                    pass
        """)
        self.write("tests/support/leak.py", "import tests.unit.test_weather")
        self.write("tests/unit/test_other.py", "import test_weather")
        result = self.report()
        self.assertEqual(codes(result), {"test-import", "version-name"})
        self.assertEqual(result["errors"], 6)

    def test_dynamic_test_reuse_cannot_bypass_support_boundary(self):
        self.write("tests/unit/test_source.py")
        self.write("tests/unit/test_reader.py", """
            from importlib import import_module
            def test_reader():
                import_module('.test_source', __package__)
        """)
        self.assertEqual(codes(self.report()), {"test-import"})

    def test_real_fixtures_are_allowed_but_support_cannot_hide_a_test(self):
        self.write("tests/support/data.py", "def inputs(): return [1, 2]")
        self.write("tests/support/test_peer.py", "def test_peer(): pass")
        self.write("tests/unit/test_reader.py", """
            from tests.support import data as fixtures
            from tests.support.test_peer import test_peer as fixture
            def test_reader():
                return fixtures.inputs()
        """)
        result = self.report()
        self.assertEqual(codes(result), {"test-import"})
        self.assertEqual([item["line"] for item in result["findings"] if item["severity"] == "error"], [2])


class ImportGraphTests(SourceTree):
    def test_loader_type_checks_are_not_dynamic_imports(self):
        header = "from importlib.machinery import ExtensionFileLoader as Loader\n"
        self.write("tests/integration/test_origin.py", header + "self.assertIsInstance(actual, Loader)")
        self.assertFalse(codes(self.report(service=header + "isinstance(actual, Loader)")))
        for expression in ("Loader(name, path)", "unknown(actual, Loader)", "isinstance(Loader, type)"):
            with self.subTest(expression=expression):
                self.assertIn("dynamic-import", codes(self.report(service=header + expression)))

    def test_permitted_arrows_including_specific_native_boundaries(self):
        result = self.report(**{
            "__main__": "from .bootstrap import main",
            "bootstrap": "from . import surface, service, extensions\nfrom .native import session",
            "surface.cli": "from .. import service, domain",
            "service": ("from . import verify, intake, modeling, decision, delivery, domain\n"
                        "from .native import session"),
            "verify": "from .delivery import integrity\nfrom . import intake, domain, decision, modeling",
            "intake.reader": "from ..native import codecs\nfrom .. import domain",
            "modeling.solve": "from ..native import kernel\nfrom .. import domain",
            "native.session": "from .. import domain\nfrom . import codecs",
            "native.codecs": "from .. import domain\nfrom . import kernel",
            "native.kernel.bridge": "from ... import _core_rs",
            "extensions.storage": "from .. import domain, decision\nfrom ..native import kernel",
            "decision.price": "from .. import domain",
            "delivery.integrity": "from .. import domain",
            "domain.values": "from . import units\nfrom dataclasses import dataclass",
            "domain.units": "from math import isfinite",
        })
        self.assertEqual(codes(result), set(), result["findings"])

    def test_no_looser_parent_escape_or_transitive_permission(self):
        for module, target in (("service", "native.kernel"), ("verify", "delivery.render"),
                               ("verify", "delivery.integrity_extra"), ("native.session", "native.kernel"),
                               ("native.kernel.bridge", "domain"), ("native.codecs", "native.session"),
                               ("decision.price", "modeling"), ("intake.data", "native.session"),
                               ("extensions.storage", "service"), ("__main__", "service")):
            with self.subTest(module=module, target=target):
                result = self.report(**{module: "import pvsyst_auto." + target})
                self.assertTrue(any(item["code"] == "import-dag" and target in item["message"] and
                                    item["path"] == PRODUCT + module.replace(".", "/") + ".py"
                                    for item in result["findings"]))

    def test_compiled_extension_private_stdlib_dependency_boundaries(self):
        result = self.report(**{
            "domain.values": "import pydantic\nimport invisible_vendor\nimport tests.support",
            "service": "from . import _core_rs\nfrom .decision import _rules\nimport pvsyst_auto.extensions",
            "decision._rules": "", "native.codecs": "import _core_rs", "surface.cli": "import mcp",
        })
        self.assertEqual(codes(result), {"compiled-import", "private-unapproved", "private-import", "core-extension",
                                         "import-dag", "stdlib-only", "dependency"})
        self.assertFalse(any(item["path"].endswith("cli.py") for item in result["findings"]))

    def test_all_cyclic_components_local_lazy_type_only_and_self(self):
        result = self.report(**{
            "domain.alpha": "from typing import TYPE_CHECKING\nif TYPE_CHECKING:\n    from . import beta",
            "domain.beta": "def lazy():\n    from .gamma import helper",
            "domain.gamma": "import importlib as lib\nlib.import_module('.alpha', __package__)",
            "domain.delta": "from builtins import __import__ as load\nload('pvsyst_auto.domain.epsilon')",
            "domain.epsilon": "import pvsyst_auto.domain.delta",
            "domain.loop": "from .loop import this",
        })
        self.assertEqual(result["graph"]["cycles"], [
            ["pvsyst_auto.domain.alpha", "pvsyst_auto.domain.beta", "pvsyst_auto.domain.gamma"],
            ["pvsyst_auto.domain.delta", "pvsyst_auto.domain.epsilon"], ["pvsyst_auto.domain.loop"],
        ])
        self.assertEqual(result["errors"], 3)
        self.assertEqual(codes(result), {"cycle"})

    def test_enumerate_constants_relative_fromlist_loops_and_alternatives(self):
        result = self.report(**{"domain.first": "", "domain.second": "", "domain.other": "", "domain.loader": """
            from importlib import import_module as load
            package = 'pvsyst_auto.' + 'domain'
            for name in ('first', 'second'):
                load(f'.{name}', package)
            __import__('', globals(), locals(), ('other',), 1)
            load('pvsyst_auto.domain.first' if enabled else 'pvsyst_auto.domain.other')
        """})
        self.assertFalse(result["errors"], result["findings"])
        self.assertEqual(result["graph"]["modules"]["pvsyst_auto.domain.loader"]["fan_out"], 3)
        self.assertEqual(sum(edge["dynamic"] for edge in result["graph"]["imports"]), 5)

    def test_unresolved_mechanisms_and_disallowed_dynamic_edges(self):
        result = self.report(service="""
            import importlib as loader
            fetch = loader.import_module
            fetch(name)
            getattr(loader, 'import_module')(f'pvsyst_auto.{part}')
            __import__('pvsyst_auto.domain.missing')
            loader.import_module('.relative')
            loader.import_module('pvsyst_auto.extensions')
            exec(source)
        """)
        self.assertEqual(codes(result), {"dynamic-import", "core-extension", "import-dag"})
        self.assertEqual([item["line"] for item in result["findings"] if item["code"] == "dynamic-import"],
                         [3, 4, 5, 6, 7, 8])

    def test_nested_reflective_and_escaping_importers_fail_closed(self):
        for source in ("__import__('importlib').import_module('pvsyst_auto.extensions')",
                       "__builtins__['__import__'](computed)",
                       "globals()['__builtins__']['__import__'](computed)",
                       "import importlib\nloaders = [importlib.import_module]\nloaders[0](name)",
                       "from importlib import import_module as use\nchoose = use if flag else other\nchoose(name)",
                       "import importlib\ngetattr(importlib, method)(name)",
                       "from importlib import *\nimport_module(name)",
                       "from runpy import run_module as launch\nlaunch(name)",
                       "from importlib.util import spec_from_file_location as spec\nspec('x', path)"):
            with self.subTest(source=source):
                self.assertIn("dynamic-import", codes(self.report(service=source)))

    def test_enumerable_run_module_and_spec_lookup_count_toward_cycles(self):
        result = self.report(**{
            "domain.one": "import runpy\nrunpy.run_module(mod_name='pvsyst_auto.domain.two')",
            "domain.two": "from importlib.util import find_spec\nfind_spec('.one', __package__)",
        })
        self.assertEqual(codes(result), {"cycle"})
        self.assertEqual(result["graph"]["cycles"], [["pvsyst_auto.domain.one", "pvsyst_auto.domain.two"]])

    def test_unresolvable_relative_levels_do_not_fall_back_to_external_imports(self):
        result = self.report(service="from .. import domain")
        self.assertEqual(codes(result), {"relative-import"})

    def test_shadowed_loader_input_not_resolved_from_another_scope(self):
        result = self.report(service="""
            from importlib import import_module
            name = 'math'
            def known():
                name = 'decimal'
                return import_module(name)
            def unknown(name):
                return import_module(name)
        """)
        self.assertEqual(codes(result), {"dynamic-import"})
        self.assertEqual(result["findings"][0]["line"], 7)
        self.assertEqual([edge["target"] for edge in result["graph"]["imports"] if edge["dynamic"]], ["decimal"])

    def test_package_initializer_participates_in_cycle(self):
        result = self.report(**{"domain.__init__": "from .values import Record",
                                "domain.values": "from pvsyst_auto.domain import registry"})
        self.assertEqual(result["graph"]["cycles"], [["pvsyst_auto.domain", "pvsyst_auto.domain.values"]])

    def test_package_reexports_are_not_self_edges_but_sibling_self_imports_are(self):
        exports = "from . import child as visible\nfrom .child import Label as Title"
        result = self.report(**{"domain.__init__": exports, "domain.child": "Label = str"})
        self.assertFalse(result["errors"], result["findings"])
        self.assertEqual(result["graph"]["modules"]["pvsyst_auto.domain"]["fan_out"], 1)
        result = self.report(**{"domain.child": "from . import child as this_module\nLabel = str"})
        self.assertEqual(result["graph"]["cycles"], [["pvsyst_auto.domain.child"]])

    def test_nested_cycles_survive_same_alias_in_unrelated_scopes(self):
        variants = (
            ("import importlib as lib", "lib.import_module('.second', __package__)"),
            ("from importlib import import_module as lib", "lib('.second', __package__)"),
            ("from builtins import __import__ as lib", "lib('', globals(), locals(), ('second',), 1)"),
        )
        for loader, expression in variants:
            with self.subTest(loader=loader):
                primary = f"""
                    def enter():
                        {loader}
                        def inner():
                            return {expression}
                        return inner
                    def unrelated():
                        from json import loads as lib
                        return lib('{{}}')
                """
                second = """
                    def delayed():
                        def nested():
                            from . import first as peer
                            return peer
                        return nested
                """
                result = self.report(**{"domain.first": primary, "domain.second": second})
                self.assertEqual(codes(result), {"cycle"})
                self.assertEqual(result["graph"]["cycles"], [["pvsyst_auto.domain.first", "pvsyst_auto.domain.second"]])

    def test_same_scope_loader_rebinding_cannot_silently_erase_import(self):
        result = self.report(service="""
            from importlib import import_module as load
            load(target)
            from json import loads as load
        """)
        self.assertIn("dynamic-import", codes(result))

    def test_fan_out_counts_distinct_modules_and_exempts_only_composition(self):
        for count in (10, 11, 20, 21):
            with self.subTest(count=count):
                leaves = {f"domain.node{index}": "" for index in range(count)}
                names = ", ".join(f"node{index}" for index in range(count))
                result = self.report(**leaves, **{"domain.hub": f"from . import {names}\nfrom . import node0"})
                self.assertEqual("fan-out" in codes(result), count > 20)
                self.assertEqual("fan-out" in codes(result, "notice"), 10 < count <= 20)
                self.assertEqual(result["graph"]["modules"]["pvsyst_auto.domain.hub"]["fan_out"], count)
        result = self.report(**{f"surface.part{index}": "" for index in range(21)},
                             bootstrap="\n".join(f"import pvsyst_auto.surface.part{index}" for index in range(21)))
        self.assertTrue(any(item["code"] == "fan-out" and item["severity"] == "notice" and
                            item["path"].endswith("bootstrap.py") for item in result["findings"]))

    def test_fan_in_review_critical_and_single_importer_are_soft(self):
        for count, level in ((1, "notice"), (12, None), (13, "review"), (30, "review"), (31, "critical")):
            with self.subTest(count=count):
                nodes = {f"domain.node{index}": "from . import core" for index in range(count)}
                result = self.report(**nodes, **{"domain.core": ""})
                self.assertFalse(result["errors"])
                self.assertEqual([item["severity"] for item in result["findings"]], [level] if level else [])


class AntiGamingTests(SourceTree):
    def test_one_caller_chain_across_aliases_and_async_methods(self):
        result = self.report(**{
            "domain.entry": "from .bridge import middle as via\ndef start(value):\n    return via(value)",
            "domain.bridge": "from .leaf import work\ndef middle(value):\n    return work(value)",
            "domain.leaf": "def work(value):\n    return value + 1",
            "domain.client": """
                class Client:
                    async def start(self, value):
                        return await self.middle(value)
                    async def middle(self, value):
                        return await self.final(value)
            """,
        })
        self.assertEqual(codes(result), {"forwarding"})
        self.assertEqual(result["errors"], 2)
        self.assertTrue(all("middle" in item["message"] for item in result["findings"] if item["code"] == "forwarding"))

    def test_two_callers_or_real_work_not_mistaken_for_passthrough(self):
        result = self.report(service="""
            def first(value):
                return common(value)
            def second(value):
                return common(value)
            def common(value):
                return transform(value)
            def transform(value):
                return work(value + 1)
        """)
        self.assertFalse(result["errors"])

    def test_lambda_and_local_forwarders_but_not_observable_writes(self):
        result = self.report(service="""
            via = lambda value: work(value)
            def start(value):
                def local(item):
                    return work(item)
                return via(value) + local(value)
            def save(value):
                state.value = work(value)
            save(1)
        """)
        self.assertEqual(codes(result), {"forwarding"})
        self.assertEqual([item["line"] for item in result["findings"]], [1, 3])

    def test_inline_dispatch_is_guarded_but_plain_data_is_not_dispatch(self):
        data = "def build(left, right):\n    values = {'left': left, 'right': right}\n    return values"
        self.assertFalse(self.report(service=data)["errors"])
        inline = "def apply(key):\n    return {'book': first, 'book': second}[key]()"
        self.assertEqual(codes(self.report(service=inline)), {"dispatch-key", "dispatch-coverage"})

    def test_registry_spelling_does_not_turn_data_into_dispatch(self):
        for expression in ("'field'", "42", "FieldSpec('power')", "{'unit': 'kW'}"):
            with self.subTest(expression=expression):
                rows = ", ".join(f"'key{index}': {expression}" for index in range(27))
                result = self.report(service="FIELD_REGISTRY = {" + rows + "}")
                self.assertFalse(result["findings"], result["findings"])

    def test_callable_tables_need_owners_even_without_a_dispatch_name(self):
        for prelude, expression in (("from .decision import choose as selected\nLOOKUP = ", "selected"),
                                    ("from . import decision\nPICKS = ", "decision.choose"),
                                    ("CONVERTERS = ", "int"), ("def factory():\n    return ", "lambda: 0"),
                                    ("from functools import partial\nROSTER = ", "partial(run, 1)")):
            with self.subTest(expression=expression):
                rows = ", ".join(f"'key{index}': {expression}" for index in range(26))
                result = self.report(service=prelude + "{" + rows + "}")
                self.assertEqual(codes(result), {"dispatch-coverage", "dispatch-owner"})
                self.assertIn("dispatch-size", codes(result, "notice"))

    def test_numeric_dispatch_keys_and_duplicate_equivalence(self):
        self.write("tests/test_codes.py", "from pvsyst_auto.service import HANDLERS\ndef test_key(): HANDLERS[1]()")
        result = self.report(service="HANDLERS = {1: receive}")
        self.assertFalse(result["errors"], result["findings"])
        result = self.report(service="HANDLERS = {1: receive, True: alternate}")
        self.assertEqual(codes(result), {"dispatch-key"})

    def test_declared_callable_table_cannot_hide_behind_parameter_values(self):
        rows = ", ".join(f"'case{index}': callback" for index in range(26))
        result = self.report(service=f"""
            from collections.abc import Callable
            def build(callback):
                choices: dict[str, Callable] = {{{rows}}}
                return choices
        """)
        self.assertEqual(codes(result), {"dispatch-owner", "dispatch-coverage"})

    def test_dead_code_uninvoked_closures_and_data_do_not_prove_coverage(self):
        source = "ROUTES = {'go': run}\ndef route(key): return ROUTES[key]()"
        prelude = "from pvsyst_auto.service import route, ROUTES\nfrom typing import TYPE_CHECKING as checking\n"
        for body in ("if False: route('go')", "if checking: route('go')", "def unused(): route('go')",
                     "return\n    route('go')", "ROUTES('go')", "route(['go'])", "ROUTES['go']",
                     "route(**{**options, 'key': 'go'})"):
            with self.subTest(body=body):
                self.write("tests/test_use.py", prelude + "def test_route():\n    " + body)
                self.assertIn("dispatch-coverage", codes(self.report(service=source)))

    def test_only_the_selector_argument_counts_as_coverage(self):
        source = "ROUTES = {'go': run}\ndef route(payload, *, action): return ROUTES.get(action)(payload)"
        prelude = "from pvsyst_auto.service import route\ndef test_route():\n    "
        self.write("tests/test_route.py", prelude + "route('go', action='other')")
        self.assertEqual(codes(self.report(service=source)), {"dispatch-coverage"})
        self.write("tests/test_route.py", prelude + "route('data', action='go')")
        self.assertFalse(self.report(service=source)["errors"])

    def test_reexport_module_with_single_consumer(self):
        result = self.report(**{"domain.api": "from .bridge import work", "domain.bridge": "from .actual import work",
                                "domain.actual": "def work():\n    return 4"})
        self.assertEqual(codes(result), {"forwarding"})

    def test_dispatch_size_edges_ownership_and_exhaustive_tests(self):
        for size in (15, 16, 25, 26):
            with self.subTest(size=size):
                entries = ", ".join(f"'case{index}': action" for index in range(size))
                calls = "".join(f"    HANDLERS['case{index}']()\n" for index in range(size))
                entry = "from pvsyst_auto.service import HANDLERS\ndef test_all():\n"
                self.write("tests/test_choices.py", entry + calls)
                result = self.report(service="HANDLERS = {" + entries + "}")
                self.assertEqual(codes(result), {"dispatch-owner"} if size > 25 else set())
                self.assertEqual("dispatch-size" in codes(result, "notice"), size > 15)

    def test_dispatch_duplicate_computed_keys_and_incidental_strings(self):
        self.write("tests/test_choices.py", "def test_other():\n    ignored = ['book', 'cancel']")
        for source in ("HANDLERS = {'book': first, 'book': second}",
                       "HANDLERS = dict([('book', first), ('book', second)])",
                       "HANDLERS = {'book': first}\nHANDLERS.update({'book': second})",
                       "HANDLERS = {'book': first} | {'book': second}",
                       "HANDLERS = {'book': first}\nHANDLERS |= {'book': second}",
                       "HANDLERS = {'book': first, unknown: second}",
                       "HANDLERS = {'book': first, **extra}"):
            with self.subTest(source=source):
                result = self.report(service=source)
                self.assertEqual(codes(result), {"dispatch-coverage", "dispatch-key"})

    def test_public_dispatch_consumer_tests_cover_only_exercised_keys(self):
        source = "HANDLERS = {'book': first, 'cancel': second}\ndef apply(key):\n    return HANDLERS[key]()"
        self.write("tests/test_choices.py", "from pvsyst_auto.service import apply\ndef test_one():\n    apply('book')")
        result = self.report(service=source)
        self.assertEqual(codes(result), {"dispatch-coverage"})
        self.assertIn("['cancel']", result["findings"][0]["message"])


class RegistryTests(SourceTree):
    def registry(self):
        names = self.policy["mcp"]["tools"]
        return {"tools": [{"name": name, "inputSchema": {"type": "object"}} for name in names], "_meta": ""}

    def test_full_compact_utf8_including_metadata_and_exact_limits(self):
        for size, level in ((30000, None), (30001, "notice"), (32000, "notice"), (32001, "error")):
            with self.subTest(size=size):
                payload = self.registry()
                payload["_meta"] = "\u96ea"
                initial = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
                payload["_meta"] += "x" * (size - len(initial))
                result = arch_report.evaluate_mcp(payload)
                self.assertEqual(result["bytes"], size)
                self.assertEqual([item["severity"] for item in result["findings"]], [level] if level else [])

    def test_depth_boundaries_both_input_and_output(self):
        for schema in ("inputSchema", "outputSchema"):
            for depth in (10, 11):
                with self.subTest(schema=schema, depth=depth):
                    payload = self.registry()
                    value = {"type": "string"}
                    for _ in range(depth - 1):
                        value = {"items": value}
                    payload["tools"][-1][schema] = value
                    result = arch_report.evaluate_mcp(payload)
                    self.assertEqual(result["schema_depth"], depth)
                    self.assertEqual(codes(result), {"mcp-depth"} if depth == 11 else set())

    def test_registry_missing_extra_duplicate_unknown_malformed_in_memory(self):
        tools = self.registry()["tools"]
        for changed in (tools[1:], tools + tools[:1], tools[:-1] + tools[:1],
                        tools[:-1] + [{"name": "other", "inputSchema": {}}], tools[:-1] + [None]):
            self.assertIn("mcp-registry", codes(arch_report.evaluate_mcp({"tools": changed})))
        self.assertIn("mcp-result", codes(arch_report.evaluate_mcp([])))
        malformed = self.registry()
        del malformed["tools"][0]["inputSchema"]
        self.assertEqual(codes(arch_report.evaluate_mcp(malformed)), {"mcp-schema"})
        self.write(PRODUCT + "service.py")
        self.assertIsNone(self.report()["mcp"])
