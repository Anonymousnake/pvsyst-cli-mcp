"""Selection contracts for the offline runner, without executing the selected suites."""
from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
import io
from pathlib import Path
import unittest
from unittest.mock import patch

from scripts import run_tests as runner


class TestTierSelection(unittest.TestCase):
    def selection(self, *arguments: str) -> set[str]:
        with patch.object(runner, "_run_parallel", return_value=0) as execute:
            self.assertEqual(runner.main([*arguments, "--workers", "2"]), 0)
        modules = execute.call_args.args[0]
        self.assertEqual(len(modules), len(set(modules)))
        return set(modules)

    def assert_serial_matches(self, arguments: tuple[str, ...], expected: set[str]) -> None:
        probe = unittest.TestSuite([unittest.FunctionTestCase(lambda: None)])
        with patch.object(unittest.TestLoader, "loadTestsFromNames", return_value=probe) as load, \
                redirect_stderr(io.StringIO()):
            self.assertEqual(runner.main([*arguments, "--workers", "1"]), 0)
        self.assertCountEqual(load.call_args.args[0], expected)

    def test_all_acceptance_modules_follow_fast_and_changed(self) -> None:
        directory = runner.REPO / "tests/unit/acceptance"
        paths = [directory / name for name in ("test_physics.py", "test_sources.py", "test_delivery.py", "nested/test_extra.py")]
        redlines = {"tests.unit.acceptance.test_physics", "tests.unit.acceptance.test_sources",
                    "tests.unit.acceptance.test_delivery", "tests.unit.acceptance.nested.test_extra"}
        self.assertEqual(runner.SUITES["acceptance"], ["tests/unit/acceptance"])
        with patch.object(Path, "rglob", return_value=paths):
            self.assertEqual(self.selection("--suite", "acceptance"), redlines)
            fast = self.selection("--suite", "fast")
            self.assertTrue(redlines <= fast)
            self.assert_serial_matches(("--suite", "fast"), fast)
            selected, _ = runner.select_changed_modules([r"tests\unit\core\test_grid.py"])
        self.assertEqual(set(selected), redlines | set(runner.ALWAYS_GUARD_MODULES) | {"tests.unit.core.test_grid"})
        with patch.object(Path, "rglob", return_value=paths[1:]):
            with self.assertRaisesRegex(SystemExit, "Missing engineering checks: test_physics.py"):
                self.selection("--tier", "small")
            with self.assertRaisesRegex(SystemExit, "Missing engineering checks: test_physics.py"):
                runner.select_changed_modules(["scripts/run_tests.py"])

    def test_parallel_method_shards_match_unittest_discovery(self) -> None:
        loader = unittest.TestLoader()
        for module in runner.SHARD_BY_METHOD_MODULES:
            with self.subTest(module=module):
                layout = runner._module_test_layout(module)
                self.assertTrue(layout)
                planned = [f"{module}.{group}.{method}" for group, methods in layout.items() for method in methods]
                discovered = [test.id() for group in loader.loadTestsFromName(module) for test in group]
                self.assertCountEqual(planned, discovered)
        self.assertFalse(loader.errors)

    def test_small_and_medium_are_focused_and_cumulative(self) -> None:
        fast = self.selection("--suite", "fast")
        related = self.selection("--suite", "related")
        unit = self.selection("--suite", "unit")
        self.assertEqual(fast, self.selection("--suite", "acceptance") | {
            "tests.unit.core.test_native_profile",
            "tests.unit.core.test_v077_voltage_catalog",
            "tests.unit.core.test_v0862_project_validation_guards",
        })
        self.assertNotIn("tests.unit.core.test_architecture_guards", fast)
        self.assertEqual(related, {
            "tests.unit.energy.test_v096_meter_coverage",
            "tests.unit.workflows.test_v096_decision_consistency",
            "tests.unit.workflows.test_v096_grid_export",
            "tests.unit.workflows.test_v097_geometry_area",
            "tests.unit.workflows.test_v098_scope",
            "tests.unit.workflows.test_v098_handover",
            "tests.unit.workflows.test_v098_revision",
            "tests.unit.workflows.test_v098_tables",
        })
        self.assertTrue(fast < fast | related < unit)
        self.assertEqual(self.selection("--tier", "small"), fast)
        self.assertEqual(self.selection("--tier", "medium"), fast | related)

    def test_missing_fixed_targets_fail_before_serial_or_parallel_execution(self) -> None:
        missing = "tests/unit/core/test_missing_fixed_target.py"
        for suite in ("fast", "related"):
            targets = [*runner.SUITES[suite], missing]
            for workers in ("1", "2"):
                with self.subTest(suite=suite, workers=workers), patch.dict(runner.SUITES, {suite: targets}), \
                        patch.object(runner, "_run_parallel") as execute, \
                        patch.object(unittest.TestLoader, "loadTestsFromNames") as load:
                    with self.assertRaisesRegex(SystemExit, "Missing test target: .*test_missing_fixed_target"):
                        runner.main(["--suite", suite, "--workers", workers])
                    execute.assert_not_called()
                    load.assert_not_called()

    def test_numerical_and_platform_probes_are_disjoint_unit_subsets(self) -> None:
        numeric = self.selection("--suite", "numeric")
        platform = self.selection("--suite", "platform")
        self.assertEqual(len(numeric), 2)
        self.assertEqual(len(platform), 4)
        self.assertFalse(numeric & platform)
        self.assertTrue((numeric | platform) < self.selection("--suite", "unit"))

    def test_offline_includes_mcp_once_and_never_loads_live_or_e2e(self) -> None:
        mcp = self.selection("--suite", "mcp")
        self.assertEqual(self.selection(), mcp)
        integration = self.selection("--suite", "integration")
        self.assertTrue(mcp < integration)
        offline = self.selection("--suite", "unit") | integration
        self.assertNotIn("tests.integration.test_live_btr_and_pan_cli", offline)
        self.assertFalse(any(name.startswith("tests.e2e.") for name in offline))
        self.assertEqual(self.selection("--suite", "all"), offline)
        self.assertEqual(self.selection("--tier", "offline"), offline)
        overlapping = runner.discover_test_modules(runner.SUITES["all"] + runner.SUITES["mcp"])
        self.assertCountEqual(overlapping, offline)
        changed, _ = runner.select_changed_modules([
            "tests/integration/test_live_btr_and_pan_cli.py", "tests/e2e/test_live.py",
        ])
        self.assertTrue(set(changed) <= offline)

    def test_serial_and_parallel_resolve_the_same_composite_targets(self) -> None:
        for arguments in (("--suite", "fast"), ("--tier", "medium"), ("--tier", "offline"), ("--suite", "all")):
            with self.subTest(arguments=arguments):
                self.assert_serial_matches(arguments, self.selection(*arguments))

    def test_ci_exclusions_skip_complete_modules_and_keep_partial_modules(self) -> None:
        profile = "tests.unit.core.test_native_profile"
        schema = "tests.unit.core.test_mcp_schema_budget"
        excluded = {profile: {"NativeProfileTests", "WindowsSelectionTests"}, schema: {"McpSchemaBudgetTests"}}
        row = dict(module=schema, tests_run=1, completed=1, failures=[], errors=[], skipped=[])
        with patch.object(runner, "discover_test_modules", return_value=[profile, schema]), \
                patch.object(runner, "load_ci_excluded_classes", return_value=excluded), \
                patch.object(runner, "_execute_target_in_worker", return_value=row) as execute, \
                redirect_stdout(io.StringIO()):
            self.assertEqual(runner.main(["--suite", "unit", "--exclude-ci-checks", "--workers", "1"]), 0)
        execute.assert_called_once_with(schema, ("McpSchemaBudgetTests",), False)

    def test_changed_and_tier_union_keeps_guardrails_and_explicit_base(self) -> None:
        medium = self.selection("--tier", "medium")
        paths = ["scripts/test_tiers.py", "tests/unit/workflows/test_v096_grid_export.py"]
        with patch.object(runner, "get_changed_files", return_value=paths) as changes, \
                redirect_stdout(io.StringIO()):
            selected = self.selection("--tier", "medium", "--changed", "main")
        changes.assert_called_once_with("main")
        self.assertEqual(selected, medium | set(runner.select_changed_modules(paths)[0]))
        self.assertTrue(medium | set(runner.ALWAYS_GUARD_MODULES) <= selected)
        self.assertIn("tests.unit.core.test_test_runner", selected)
        self.assertIn("tests.unit.core.test_test_tiers", selected)
        self.assertIn("tests.integration.test_mcp_entrypoint", selected)

    def test_changed_adds_explicit_suites_but_not_the_default_mcp_suite(self) -> None:
        paths = ["tests/integration/test_meter_comparison.py"]
        expected = self.selection("--suite", "acceptance") | set(runner.ALWAYS_GUARD_MODULES)
        expected.add("tests.integration.test_meter_comparison")
        with patch.object(runner, "get_changed_files", return_value=paths), redirect_stdout(io.StringIO()):
            self.assertEqual(self.selection("--changed"), expected)
            for suite in ("fast", "mcp"):
                combined = self.selection("--suite", suite, "--changed")
                self.assertEqual(combined, expected | self.selection("--suite", suite))

    def test_uncertain_changes_keep_unit_and_known_integration_targets(self) -> None:
        unit = self.selection("--suite", "unit")
        for path in ("pyproject.toml", "tests/unit/helpers.py", "tests/unit/core/test_deleted.py", "unknown.cfg"):
            with self.subTest(path=path):
                modules, reason = runner.select_changed_modules([path, "tests/integration/test_meter_comparison.py"])
                self.assertIn("unit suite", reason)
                self.assertCountEqual(modules, unit | {"tests.integration.test_meter_comparison"})
        self.assertCountEqual(runner.select_changed_modules([])[0], unit)

    def test_each_changed_source_needs_an_offline_edge_beyond_mandatory_checks(self) -> None:
        paths = ["src/pvsyst_auto/engineering/economics.py", "src/pvsyst_auto/native/cli.py"]
        expected = self.selection("--suite", "unit") | {"tests.integration.test_meter_comparison"}
        for edges in (set(), {"tests.integration.test_live_btr_and_pan_cli"}, {"tests.unit.core.test_grid"}):
            direct = {
                "pvsyst_auto.engineering.economics": {"tests.integration.test_meter_comparison"},
                "pvsyst_auto.native.cli": edges,
            }
            with patch.dict(runner.SUITES, acceptance=["tests/unit/core/test_grid.py"]), \
                    patch.object(runner, "_build_dependency_index", return_value=({}, direct)):
                modules, reason = runner.select_changed_modules(paths)
            self.assertIn("no non-hub test edges", reason)
            self.assertIn("unit suite", reason)
            self.assertCountEqual(modules, expected)
