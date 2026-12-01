"""Unit tests for the parallel, change-aware test runner scripts."""
from __future__ import annotations

import importlib.util
import io
from contextlib import redirect_stdout
from pathlib import Path
import unittest


REPO = Path(__file__).resolve().parents[3]


def _load_runner():
    spec = importlib.util.spec_from_file_location("_test_run_tests_mod", REPO / "scripts" / "run_tests.py")
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class TestRunnerTests(unittest.TestCase):
    def test_select_changed_modules_maps_src_and_test_paths(self) -> None:
        runner = _load_runner()

        mods, _ = runner.select_changed_modules(["src/pvsyst_auto/engineering/economics.py"])
        self.assertIn("tests.unit.workflows.test_economics", mods)
        self.assertIn("tests.unit.workflows.test_excel_report", mods)
        self.assertIn("tests.unit.core.test_architecture_guards", mods)
        self.assertIn("tests.unit.core.test_mcp_schema_budget", mods)
        self.assertNotIn("tests.unit.weather.test_weather", mods)

        direct_mods, _ = runner.select_changed_modules(["tests/unit/core/test_grid.py"])
        self.assertEqual(
            direct_mods,
            sorted({
                "tests.unit.core.test_grid",
                "tests.unit.core.test_architecture_guards",
                "tests.unit.core.test_mcp_schema_budget",
            }),
        )

        shared_mods, reason = runner.select_changed_modules(["tests/_fixtures.py"])
        self.assertIn("fast suite", reason)
        self.assertGreater(len(shared_mods), 20)

    def test_ci_exclusion_filters_only_ci_classes_and_preserves_siblings(self) -> None:
        runner = _load_runner()
        excluded = runner.load_ci_excluded_classes()
        self.assertIn("tests.integration.test_mcp_entrypoint", excluded)
        self.assertIn("PackageEntrypointTests", excluded["tests.integration.test_mcp_entrypoint"])
        self.assertNotIn("ToolGroupGuidanceTests", excluded["tests.integration.test_mcp_entrypoint"])

        class Alpha(unittest.TestCase):
            def test_a(self) -> None:
                pass

        class Beta(unittest.TestCase):
            def test_b(self) -> None:
                pass

        suite = unittest.TestSuite([
            unittest.defaultTestLoader.loadTestsFromTestCase(Alpha),
            unittest.defaultTestLoader.loadTestsFromTestCase(Beta),
        ])
        filtered = runner.filter_suite_excluding_classes(suite, {"Alpha"})
        self.assertEqual(filtered.countTestCases(), 1)
        remaining = [t.__class__.__name__ for sub in filtered for t in sub]
        self.assertEqual(remaining, ["Beta"])

    def test_parallel_runner_executes_workers_prints_timings_and_propagates_errors(self) -> None:
        runner = _load_runner()
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = runner._run_parallel(
                [
                    "tests.unit.core.test_architecture_guards",
                    "tests.unit.core.test_native_profile",
                ],
                workers=2,
                excluded_map={},
                verbose=False,
                timings_n=2,
                real_fsync=False,
            )
        out = buf.getvalue()
        self.assertEqual(rc, 0, out)
        self.assertIn("Top 2 slowest modules", out)
        self.assertIn("Top 2 slowest test cases", out)
        self.assertIn("OK", out)

        err_buf = io.StringIO()
        with redirect_stdout(err_buf):
            rc_fail = runner._run_parallel(
                ["tests.unit.core.does_not_exist_module_xyz"],
                workers=1,
                excluded_map={},
                verbose=False,
                timings_n=0,
                real_fsync=False,
            )
        self.assertEqual(rc_fail, 1)
        self.assertIn("FAILED", err_buf.getvalue())


if __name__ == "__main__":
    unittest.main()
