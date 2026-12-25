"""Unit tests for the parallel, change-aware test runner scripts."""
from __future__ import annotations

import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
import unittest
from unittest.mock import MagicMock, patch

from pvsyst_auto.native import _csv_cache, cli as native_cli


REPO = Path(__file__).resolve().parents[3]


def _load_script(name: str, rel_path: str):
    spec = importlib.util.spec_from_file_location(name, REPO / rel_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _load_runner():
    return _load_script("_test_run_tests_mod", "scripts/run_tests.py")


class _SolR1UnexpectedSuccessCase(unittest.TestCase):
    @unittest.expectedFailure
    def check_passes_unexpectedly(self) -> None:
        self.assertTrue(True)


class _SolR1StdinReadCase(unittest.TestCase):
    def check_stdin_is_eof_not_protocol(self) -> None:
        self.assertEqual(sys.stdin.read(), "")


class _SkippedCase(unittest.TestCase):
    def check_skipped(self) -> None:
        self.skipTest("deliberately skipped")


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
                *runner.discover_test_modules(["tests/unit/acceptance"]),
            }),
        )

        shared_mods, reason = runner.select_changed_modules(["tests/_fixtures.py"])
        self.assertIn("unit suite", reason)
        self.assertEqual(shared_mods, sorted(runner.discover_test_modules(["tests/unit"])))

    def test_rust_changes_select_core_including_parity(self) -> None:
        runner = _load_runner()
        core = set(runner.discover_test_modules(runner.SUITES["core"]))
        for path in ("rust/pvsyst_core_rs/src/lib.rs", r"rust\pvsyst_core_rs\Cargo.toml"):
            with self.subTest(path=path):
                selected, _ = runner.select_changed_modules([path])
                self.assertIn("tests.unit.core.test_rust_parity", selected)
                self.assertTrue(core.issubset(selected))

    def test_ci_covers_every_offline_integration_module_and_class(self) -> None:
        ci = _load_script("_test_ci_checks_mod", "scripts/ci_checks.py")
        selected = ci.discover_ci_suites()
        self.assertEqual(len(selected), len(set(selected)))
        excluded = _load_runner().load_ci_excluded_classes()
        self.assertEqual(set(selected), {f"{mod}.{cls}" for mod, names in excluded.items() for cls in names})
        expected = {
            ".".join(path.relative_to(REPO).with_suffix("").parts)
            for path in (REPO / "tests/integration").rglob("test_*.py")
            if path != REPO / "tests/integration/test_live_btr_and_pan_cli.py"
        }
        covered = {name.rsplit(".", 1)[0] for name in selected if name.startswith("tests.integration.")}
        self.assertEqual(covered, expected)
        loader = unittest.TestLoader()
        for module in sorted(expected):
            with self.subTest(module=module):
                cases = loader.loadTestsFromName(module)
                self.assertGreater(cases.countTestCases(), 0)
                for group in cases:
                    for test in group:
                        self.assertIn(test.id().rsplit(".", 1)[0], selected)

    def test_ci_exclusion_filters_only_ci_classes_and_preserves_siblings(self) -> None:
        runner = _load_runner()
        excluded = runner.load_ci_excluded_classes()
        self.assertIn("tests.integration.test_mcp_entrypoint", excluded)
        self.assertIn("PackageEntrypointTests", excluded["tests.integration.test_mcp_entrypoint"])
        self.assertIn("ToolGroupGuidanceTests", excluded["tests.integration.test_mcp_entrypoint"])
        self.assertIn("ArchitectureGuardTests", excluded["tests.unit.core.test_architecture_guards"])
        self.assertEqual(excluded["tests.unit.core.test_mcp_schema_budget"], {"McpSchemaBudgetTests"})
        self.assertNotIn("tests.integration.test_live_btr_and_pan_cli", excluded)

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

    def test_all_skipped_selection_fails_serial_and_parallel(self) -> None:
        runner = _load_runner()
        skipped = "tests.unit.core.test_test_runner._SkippedCase.check_skipped"
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            suite = unittest.TestSuite([_SkippedCase("check_skipped")])
            with patch.object(unittest.TestLoader, "discover", return_value=suite):
                self.assertEqual(runner.main(["--suite", "core", "--workers", "1"]), 1)
            # A fixture skip is reported in result.skipped but not result.testsRun.
            class UnsupportedFixture(_SkippedCase):
                @classmethod
                def setUpClass(cls):
                    raise unittest.SkipTest("deliberately skipped fixture")

            mixed = unittest.TestSuite([UnsupportedFixture("check_skipped"), unittest.FunctionTestCase(lambda: None)])
            with patch.object(unittest.TestLoader, "discover", return_value=mixed):
                self.assertEqual(runner.main(["--suite", "core", "--workers", "1"]), 0)

            for other, expected in ((skipped, 1), ("tests.unit.core.test_native_profile", 0)):
                with self.subTest(other=other):
                    rc = runner._run_parallel(
                        [skipped, other], workers=2, excluded_map={}, verbose=False,
                        timings_n=0, real_fsync=False,
                    )
                    self.assertEqual(rc, expected)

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

    def test_sol_r1_csv_cache_toctou_budget_and_strip_parity(self) -> None:
        _csv_cache.clear_csv_cache()
        self.addCleanup(_csv_cache.clear_csv_cache)
        csv_a = "date;E_Grid\r\n;kW\r\n01/01/24 00:00;\x1c12.5\x1f\r\n01/01/24 01:00;15.0\r\n"
        csv_b = "date;E_Grid\r\n;kW\r\n01/01/24 00:00;999.0\r\n01/01/24 01:00;888.0\r\n"
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "race.csv"
            p_copy = Path(tmp) / "copy_a.csv"
            p.write_bytes(csv_a.encode("utf-8"))
            p_copy.write_bytes(csv_a.encode("utf-8"))

            # Replace the file after the real bounded read. Replacing the decoder
            # instead would bypass both the normal lookup and cache insertion.
            replacement = Path(tmp) / "replacement.csv"
            replacement.write_bytes(csv_b.encode("utf-8"))
            read_bytes = _csv_cache._read_bounded_bytes

            def read_and_replace(path, limit):
                raw = read_bytes(path, limit)
                replacement.replace(p)
                return raw

            with patch.object(_csv_cache, "_read_bounded_bytes", side_effect=read_and_replace):
                rows_first = list(native_cli.iter_result_csv(p, strict=True))
            self.assertEqual([row[1] for _, row in rows_first], [12.5, 15.0])
            self.assertEqual(len(_csv_cache._CACHE), 1)
            cached_a = next(iter(_csv_cache._CACHE.values()))

            # Identical bytes at another path must hit the original table, not reparse A.
            table_type = _csv_cache.ColumnarResultTable
            with patch.object(table_type, "iter_rows", autospec=True, side_effect=table_type.iter_rows) as hit:
                rows_copy = list(native_cli.iter_result_csv(p_copy, strict=True))
            hit.assert_called_once_with(cached_a)
            self.assertEqual(rows_copy, rows_first)

            # The replaced path must select B without poisoning A's content key.
            rows_b = list(native_cli.iter_result_csv(p, strict=True))
            self.assertEqual([row[1] for _, row in rows_b], [999.0, 888.0])
            self.assertEqual(len(_csv_cache._CACHE), 2)
            self.assertEqual(list(native_cli.iter_result_csv(p_copy, strict=True)), rows_first)

            # Enforce entry and aggregate cell memory budgets.
            _csv_cache.clear_csv_cache()
            with patch.object(_csv_cache, "_MAX_ENTRY_CELLS", 4), patch.object(_csv_cache, "_MAX_CACHE_CELLS", 5):
                list(native_cli.iter_result_csv(p, strict=True))
                self.assertEqual(_csv_cache._TOTAL_CELLS, 4)
                list(native_cli.iter_result_csv(p_copy, strict=True))
                self.assertEqual(len(_csv_cache._CACHE), 1)
                self.assertEqual(_csv_cache._TOTAL_CELLS, 4)
                big = Path(tmp) / "big.csv"
                big.write_bytes(
                    b"date;A;B\r\n;kW;kW\r\n01/01/24 00:00;1;2\r\n01/01/24 01:00;3;4\r\n"
                )
                rows_big = list(native_cli.iter_result_csv(big, strict=True))
                self.assertEqual(len(rows_big), 2)
                self.assertLessEqual(_csv_cache._TOTAL_CELLS, 5)

    def test_sol_r1_changed_relative_import_porcelain_bad_ref_and_deleted_src(self) -> None:
        runner = _load_runner()
        runner._build_dependency_index.cache_clear()

        # P2 #3: relative `from ._csv_cache import ...` inside native/cli.py must resolve to native._csv_cache.
        mods, _ = runner.select_changed_modules(["src/pvsyst_auto/native/_csv_cache.py"])
        self.assertIn("tests.unit.core.test_pvsyst", mods)
        self.assertIn("tests.unit.core.test_results", mods)

        # P2 #4: NUL-delimited porcelain retains both rename paths and untracked files.
        parsed = runner._parse_porcelain_z(b"R  new file.py\0old file.py\0?? dir/untracked.py\0")
        self.assertEqual(parsed, ["new file.py", "old file.py", "dir/untracked.py"])

        # Bad explicit base ref must fail rather than silently running only 2 guards.
        with self.assertRaises(SystemExit):
            runner.get_changed_files("nonexistent_ref_sol_r1_xyz")

        del_mods, del_reason = runner.select_changed_modules(["src/pvsyst_auto/deleted_module_sol_r1.py"])
        self.assertIn("deleted source module", del_reason)
        self.assertIn("unit suite", del_reason)
        self.assertEqual(del_mods, sorted(runner.discover_test_modules(["tests/unit"])))

    def test_sol_r1_worker_crash_stdin_eof_unexpected_success_fsync_and_fractional_dc(self) -> None:
        runner = _load_runner()
        ci_mod = _load_script("_test_ci_checks_mod", "scripts/ci_checks.py")

        # P2 #1: test reading stdin inside worker loop gets EOF and never deadlocks next request.
        proc = subprocess.Popen(
            [sys.executable, str(REPO / "scripts" / "run_tests.py"), "--_worker-loop"],
            cwd=str(REPO),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
        )
        assert proc.stdin is not None and proc.stdout is not None
        try:
            for target in (
                "tests.unit.core.test_test_runner._SolR1StdinReadCase.check_stdin_is_eof_not_protocol",
                "tests.unit.core.test_test_runner._SolR1UnexpectedSuccessCase.check_passes_unexpectedly",
            ):
                proc.stdin.write(json.dumps({"target": target, "exclude": [], "real_fsync": False}) + "\n")
                proc.stdin.flush()
                line = proc.stdout.readline()
                row = json.loads(line)
                if "StdinReadCase" in target:
                    self.assertEqual(row["failures"], [])
                    self.assertEqual(row["errors"], [])
                    self.assertEqual(row["tests_run"], 1)
                else:
                    # P2 #2: unexpectedSuccesses serialized and treated as failure.
                    self.assertEqual(len(row["unexpected_successes"]), 1)
        finally:
            proc.stdin.close()
            proc.stdout.close()
            self.assertEqual(proc.wait(timeout=10), 0)

        # P2 #2: parent fails on unexpectedSuccess.
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc_unexp = runner._run_parallel(
                ["tests.unit.core.test_test_runner._SolR1UnexpectedSuccessCase.check_passes_unexpectedly"],
                workers=1,
                excluded_map={},
                verbose=False,
                timings_n=0,
                real_fsync=False,
            )
        self.assertEqual(rc_unexp, 1)
        self.assertIn("UNEXPECTED SUCCESS", buf.getvalue())

        # P1 #2: worker exiting with nonzero code after sending valid JSON still fails parent.
        fake_proc = MagicMock()
        fake_proc.stdin = io.StringIO()
        fake_proc.stdout = io.StringIO(
            json.dumps({
                "module": "tests.unit.core.test_native_profile",
                "elapsed": 0.01,
                "tests_run": 1,
                "completed": 1,
                "failures": [],
                "errors": [],
                "unexpected_successes": [],
                "skipped": [],
                "timings": [],
            }) + "\n"
        )
        fake_proc.wait.return_value = 9
        fake_proc.poll.return_value = 9
        crash_buf = io.StringIO()
        with patch.object(runner.subprocess, "Popen", return_value=fake_proc), redirect_stdout(crash_buf):
            rc_crash = runner._run_parallel(
                [
                    "tests.unit.core.test_native_profile",
                    "tests.unit.core.test_state_dir",
                ],
                workers=2,
                excluded_map={},
                verbose=False,
                timings_n=0,
                real_fsync=False,
            )
        self.assertEqual(rc_crash, 1)
        self.assertIn("returncode=9", crash_buf.getvalue())

        # P2 #7: ci_checks._exec_suite restores os.fsync cleanly across real_fsync=False -> True.
        orig_fsync = os.fsync
        seen_fsync = []

        class _ProbeFsync(unittest.TestCase):
            def test_check(self) -> None:
                seen_fsync.append(os.fsync)

        with patch.object(unittest.defaultTestLoader, "loadTestsFromName",
                          side_effect=lambda _n: unittest.defaultTestLoader.loadTestsFromTestCase(_ProbeFsync)):
            ci_mod._exec_suite("probe_off", real_fsync=False)
            self.assertIs(os.fsync, orig_fsync)
            ci_mod._exec_suite("probe_on", real_fsync=True)
        self.assertEqual(len(seen_fsync), 2)
        self.assertIsNot(seen_fsync[0], ci_mod._ORIG_FSYNC)
        self.assertIs(seen_fsync[1], ci_mod._ORIG_FSYNC)
        self.assertIs(os.fsync, orig_fsync)

        # P2 #8: fractional dc_kw in design_selector fixture is not truncated before caching.
        from tests.unit.workflows.test_design_selector import _design_selector_csv_body
        body = _design_selector_csv_body(2.649057759539697, 0.83, 1.05, False)
        day_line = next(ln for ln in body.splitlines() if " 08:00;" in ln)
        parts = day_line.split(";")
        self.assertEqual(parts[1], "1.2")
        self.assertEqual(parts[2], "1.236")


if __name__ == "__main__":
    unittest.main()
