"""Offline controls for the test inventory, launcher and shared synthetic fixtures."""

from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta
import io
import os
from pathlib import Path
import sys
from types import ModuleType
import unittest
from unittest.mock import patch

from scripts import run_tests, test_tiers
from tests.support import fake_cli
from tests.support.mcp_harness import McpError, McpHarness, compact_json
from tests.support.native_fixtures import results_csv
from tests.support.weather_fixtures import weather_csv
from tests.support.workspace import seed_checkout, temporary_workspace


class WorkspaceTests(unittest.TestCase):
    def test_disposable_roots_and_confined_text(self):
        with temporary_workspace() as first, temporary_workspace() as second:
            self.assertNotEqual(first.root, second.root)
            saved = first.write_text("input/site.txt", "synthetic ±1\n")
            self.assertEqual(saved.read_text(encoding="utf-8"), "synthetic ±1\n")
            self.assertFalse((second.root / "input").exists())
            for invalid in ("../outside", saved):
                with self.assertRaises(ValueError):
                    first.write_text(invalid, "rejected")
        self.assertFalse(first.root.exists())
        self.assertFalse(second.root.exists())

    def test_profile_and_temp_are_private_without_changing_parent(self):
        before = Path.cwd()
        with temporary_workspace() as workspace, patch.dict(os.environ, {"PARENT_ONLY": "sentinel"}):
            environment = workspace.environment()
            self.assertNotIn("PARENT_ONLY", environment)
            for key in ("HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "TMP", "TEMP", "TMPDIR"):
                directory = Path(environment[key])
                self.assertTrue(directory.is_relative_to(workspace.root))
                self.assertTrue(directory.is_dir())
            self.assertEqual(Path.cwd(), before)
            self.assertEqual(os.environ["PARENT_ONLY"], "sentinel")


class FixtureTests(unittest.TestCase):
    def test_weather_alignment_and_explicit_wind(self):
        rows = weather_csv(hours=8760, wind=True).splitlines()
        self.assertEqual(len(rows), 8762)
        self.assertEqual(rows[0], "timestamp;GlobHor;T_Amb;WindVel")
        self.assertEqual(rows[1], "ISO8601;W/m2;degC;m/s")
        start = datetime(2025, 1, 1)
        stamps = [datetime.fromisoformat(row.split(";")[0]) for row in rows[2:]]
        self.assertEqual(stamps, [start + timedelta(hours=index) for index in range(8760)])
        self.assertNotIn("WindVel", weather_csv())
        self.assertEqual(weather_csv(), weather_csv(hours=24))

    def test_weather_and_readback_share_hourly_wind_samples_and_units(self):
        weather = [line.split(";") for line in weather_csv(wind=True).splitlines()]
        results = [line.split(";") for line in results_csv(wind=True).splitlines()]
        for table in (weather, results):
            self.assertEqual(table[0].count("WindVel"), 1)
            self.assertEqual(table[1][table[0].index("WindVel")], "m/s")
            self.assertEqual(len(table), 26)
            for index, row in enumerate(table[2:]):
                self.assertEqual(len(row), len(table[0]))
                self.assertEqual(row[0], f"2025-01-01T{index:02}:00:00")
                self.assertEqual(float(row[table[0].index("WindVel")]), 2.5)
        with self.assertRaisesRegex(ValueError, "mapped wind"):
            weather_csv(fault="wind_unit")

    def test_bad_weather_samples_are_intentional(self):
        gap = weather_csv(hours=3, fault="gap").splitlines()
        self.assertTrue(gap[3].startswith("2025-01-01T02:00:00;"))
        duplicate = weather_csv(hours=3, fault="duplicate").splitlines()
        self.assertEqual(duplicate[2], duplicate[3])
        self.assertIn(";NaN", weather_csv(fault="nonfinite"))
        self.assertIn(";km/h", weather_csv(wind=True, fault="wind_unit"))
        with self.assertRaises(ValueError):
            weather_csv(fault="unknown")

    def test_results_distinguish_zero_missing_and_inconsistent_loss(self):
        header, units, *rows = results_csv(wind=True).splitlines()
        self.assertEqual(header, "timestamp;E_Grid;IL_Pmax;IL_Imax;WindVel")
        self.assertTrue(units.endswith(";m/s"))
        self.assertEqual(rows[12], "2025-01-01T12:00:00;1.5;0;0;2.5")
        self.assertEqual(len(rows), 24)
        self.assertNotIn("IL_Imax", results_csv(fault="missing_channel"))
        self.assertIn(";-1;", results_csv(fault="negative_loss"))
        self.assertIn(";km/h", results_csv(wind=True, fault="wind_unit"))
        self.assertNotIn("WindVel", results_csv())

    def test_timeout_mode_blocks_past_the_default_deadline_without_output(self):
        with temporary_workspace() as workspace, patch.object(fake_cli, "sleep") as wait:
            with redirect_stderr(io.StringIO()) as errors:
                code = fake_cli.main(workspace.root, ["--mode", "timeout"])
            self.assertEqual(code, 124)
            self.assertIn("Synthetic timeout started", errors.getvalue())
            wait.assert_called_once_with(60)
            self.assertFalse((workspace.root / "native/results.csv").exists())

    def test_fake_cli_distinguishes_error_missing_and_malformed_output(self):
        for mode in ("error", "no_output", "malformed"):
            with self.subTest(mode=mode), temporary_workspace() as workspace:
                workspace.write_text("native/Demo.SFI", "viE_Grid\n")
                output = workspace.root / "native/results.csv"
                with redirect_stderr(io.StringIO()) as errors, redirect_stdout(io.StringIO()) as reports:
                    code = fake_cli.main(workspace.root, ["--mode", mode])
                if mode == "error":
                    self.assertEqual(code, 7)
                    self.assertIn("Synthetic process failure", errors.getvalue())
                    self.assertEqual(reports.getvalue(), "")
                else:
                    self.assertEqual(code, 0, errors.getvalue())
                if mode == "malformed":
                    self.assertEqual(output.read_text(encoding="utf-8"), "not a results table\n")
                else:
                    self.assertFalse(output.exists())


class McpHarnessTests(unittest.TestCase):
    def test_detached_requests_ids_and_compact_utf8(self):
        seen = []

        def exchange(request):
            seen.append(request)
            return {"jsonrpc": "2.0", "id": request["id"], "result": {"tools": [{"name": "pv_status"}]}}

        client = McpHarness(exchange)
        params = {"arguments": {"label": "±1"}, "name": "pv_status"}
        result = client.request("tools/list")
        client.request("tools/call", params)
        params["arguments"].clear()
        self.assertEqual(seen[0], {"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        self.assertEqual(seen[1]["id"], 2)
        self.assertEqual(seen[1]["params"]["arguments"], {"label": "±1"})
        self.assertEqual(compact_json(result), b'{"tools":[{"name":"pv_status"}]}')
        self.assertEqual(compact_json("±1"), '"±1"'.encode("utf-8"))
        with self.assertRaises(ValueError):
            compact_json(float("nan"))

    def test_transport_errors_are_not_tool_results(self):
        reply = {"jsonrpc": "2.0", "id": 1, "error": {"code": -32601, "message": "unknown method"}}
        with self.assertRaisesRegex(McpError, "unknown method") as raised:
            McpHarness(lambda request: reply).request("unknown")
        self.assertEqual(raised.exception.code, -32601)
        invalid = (
            {**reply, "result": {}}, {**reply, "id": True}, {**reply, "id": 2},
            {**reply, "error": {}}, {"jsonrpc": "2.0", "id": 1}, {},
        )
        for envelope in invalid:
            with self.subTest(envelope=envelope), self.assertRaises(ValueError):
                McpHarness(lambda request: envelope).request("tools/list")
        tool_error = {"jsonrpc": "2.0", "id": 1, "result": {"isError": True}}
        result = McpHarness(lambda request: tool_error).request("tools/call")
        self.assertTrue(result["isError"])


class RunnerTests(unittest.TestCase):
    def setUp(self):
        workspace_context = temporary_workspace()
        self.workspace = workspace_context.__enter__()
        self.addCleanup(workspace_context.__exit__, None, None, None)
        self.repo = seed_checkout(self.workspace)

    def test_inventory_is_sorted_disjoint_and_does_not_import(self):
        self.workspace.write_text("checkout/tests/unit/core/__init__.py", "")
        self.workspace.write_text("checkout/tests/support/__init__.py", "")
        for name in ("live/test_manual", "integration/test_flow", "unit/test_z", "unit/core/test_a"):
            self.workspace.write_text(f"checkout/tests/{name}.py", "raise AssertionError('imported')\n")
        self.workspace.write_text("checkout/tests/support/helpers.py", "")
        modules = test_tiers.inventory(self.repo)
        self.assertEqual([entry.tier for entry in modules], ["unit", "unit", "integration", "live"])
        offline = test_tiers.select_modules(modules, "all")
        self.assertEqual([entry.name for entry in offline], [
            "tests.unit.core.test_a", "tests.unit.test_z", "tests.integration.test_flow",
        ])
        self.assertEqual(test_tiers.select_modules(modules, "unit", "test_a.py"), modules[:1])
        self.assertEqual(test_tiers.select_modules(modules, "live"), modules[-1:])
        with self.assertRaisesRegex(ValueError, "No test modules"):
            test_tiers.select_modules(modules, "all", focus="tests.live.test_manual")
        with self.assertRaisesRegex(ValueError, "No test modules"):
            test_tiers.select_modules(modules, "unit", "absent*.py")

    def test_missing_root_tier_or_intermediate_marker_fails_before_import(self):
        self.workspace.write_text("checkout/tests/unit/group/deep/__init__.py", "")
        self.workspace.write_text("checkout/tests/unit/group/deep/test_nested.py", "raise AssertionError('imported')\n")
        with patch.object(run_tests, "REPO", self.repo), redirect_stderr(io.StringIO()) as errors:
            self.assertEqual(run_tests.main(["--suite", "unit"]), 2)
        self.assertIn("Missing package marker: tests/unit/group/__init__.py", errors.getvalue())
        self.workspace.write_text("checkout/tests/unit/group/__init__.py", "")
        for package in ("tests", "tests/unit", "tests/unit/group/deep"):
            with self.subTest(package=package):
                marker = self.repo / package / "__init__.py"
                marker.unlink()
                with self.assertRaisesRegex(ValueError, f"Missing package marker: {package}/__init__.py"):
                    test_tiers.inventory(self.repo)
                marker.touch()

    def test_unclassified_or_invalid_files_fail_before_filtering(self):
        self.workspace.write_text("checkout/tests/unit/test_valid.py", "")
        for name in ("test_root", "support/test_hidden", "extra/test_stray", "unit/helper", "live/test-bad"):
            with self.subTest(name=name):
                path = self.workspace.write_text(f"checkout/tests/{name}.py", "")
                with self.assertRaisesRegex(ValueError, "Unclassified"):
                    test_tiers.inventory(self.repo)
                path.unlink()
        self.workspace.write_text("checkout/tests/unit/invalid-name/test_bad.py", "")
        with self.assertRaisesRegex(ValueError, "Invalid test module"):
            test_tiers.inventory(self.repo)

    def test_hard_link_cannot_register_the_same_file_twice(self):
        path = self.workspace.write_text("checkout/tests/unit/test_once.py", "")
        (self.repo / "tests/integration/test_again.py").hardlink_to(path)
        with self.assertRaisesRegex(ValueError, "Duplicate test module"):
            test_tiers.inventory(self.repo)

class SelectionTests(unittest.TestCase):
    def test_serial_worker_count_is_explicit(self):
        self.assertEqual(run_tests._arguments(["--workers", "1"]).workers, 1)
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as exit:
            run_tests._arguments(["--workers", "2"])
        self.assertEqual(exit.exception.code, 2)

    def test_unknown_suite_or_unassigned_entry_is_not_a_filter(self):
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as exit:
            run_tests._arguments(["--suite", "unknown"])
        self.assertEqual(exit.exception.code, 2)
        with self.assertRaisesRegex(ValueError, "Unknown test suite"):
            test_tiers.select_modules((), "unknown")
        orphan = test_tiers.TestModule("unknown", "tests.other.test_orphan", Path("test_orphan.py"))
        with self.assertRaisesRegex(ValueError, "Unassigned test module"):
            test_tiers.select_modules((orphan,), "all")

    def test_live_needs_both_explicit_arguments(self):
        for argv in (["--suite", "live"], ["--allow-live"], ["--suite", "all", "--allow-live"],
                     ["--suite", "live", "--allow-l"]):
            with self.subTest(argv=argv), redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as exit:
                run_tests._arguments(argv)
            self.assertEqual(exit.exception.code, 2)
        accepted = run_tests._arguments(["--suite", "live", "--allow-live"])
        self.assertEqual(accepted.suite, "live")
        self.assertTrue(accepted.allow_live)
        self.assertEqual(run_tests._arguments([]).suite, "unit")

    def _run_probe(self, module: ModuleType, *args: str) -> tuple[int, str]:
        module.__file__ = __file__
        entry = test_tiers.TestModule("unit", module.__name__, Path(__file__).resolve())
        output = io.StringIO()
        with (patch.object(test_tiers, "inventory", return_value=(entry,)),
              patch.dict(sys.modules, {module.__name__: module}),
              patch.object(sys.modules["tests.unit"], "test_probe", module, create=True)):
            with redirect_stderr(output), redirect_stdout(output):
                code = run_tests.main(list(args))
        return code, output.getvalue()

    def test_empty_or_duplicate_discovery_is_not_green(self):
        module = ModuleType("tests.unit.test_probe")
        code, output = self._run_probe(module, "--suite", "integration")
        self.assertEqual(code, 2)
        self.assertIn("No test modules", output)
        code, output = self._run_probe(module)
        self.assertEqual(code, 2)
        self.assertIn("No tests discovered", output)

        class Probe(unittest.TestCase):
            def test_once(self):
                self.fail("must not run")

        module.Probe = Probe
        module.Alias = Probe
        code, output = self._run_probe(module)
        self.assertEqual(code, 2)
        self.assertIn("Duplicate test ID", output)

    def test_blank_focus_or_unmatched_pattern_does_not_fall_back_to_all(self):
        module = ModuleType("tests.unit.test_probe")
        for option, value, reason in (
            ("--focus", "", "--focus must not be blank"),
            ("--focus", "   ", "--focus must not be blank"),
            ("--pattern", "test_absent_*.py", "No test modules selected"),
        ):
            with self.subTest(option=option, value=value):
                code, output = self._run_probe(module, option, value)
                self.assertEqual(code, 2)
                self.assertIn(reason, output)
                self.assertNotIn("Selected modules:", output)

    def test_skips_are_reported_even_with_a_passing_case(self):
        class Probe(unittest.TestCase):
            def test_pass(self):
                self.assertEqual(2 + 2, 4)

            def test_skip(self):
                self.skipTest("synthetic skip")

        module = ModuleType("tests.unit.test_probe")
        module.Probe = Probe
        code, output = self._run_probe(module)
        self.assertEqual(code, 1)
        self.assertIn("SKIP:", output)
        self.assertIn("synthetic skip", output)
        self.assertIn("Ran 2 tests", output)

    def test_success_exit_in_class_setup_is_an_incomplete_run(self):
        class Probe(unittest.TestCase):
            @classmethod
            def setUpClass(cls):
                raise SystemExit(0)

            def test_never_started(self):
                self.fail("setup should have interrupted this case")

        module = ModuleType("tests.unit.test_probe")
        module.Probe = Probe
        code, output = self._run_probe(module)
        self.assertEqual(code, 1)
        self.assertIn("Incomplete run", output)
        self.assertIn("SystemExit: 0", output)

    def test_dotted_focus_and_listing_never_expand_selection(self):
        class Probe(unittest.TestCase):
            def test_one(self):
                self.fail("list must not execute tests")

            def test_one_more(self):
                self.fail("prefix collision")

        module = ModuleType("tests.unit.test_probe")
        Probe.__module__ = module.__name__
        Probe.__qualname__ = "Probe"
        module.Probe = Probe
        name = "tests.unit.test_probe.Probe.test_one"
        code, output = self._run_probe(module, "--focus", name, "--list")
        self.assertEqual(code, 0, output)
        self.assertIn(name, output)
        self.assertNotIn("test_one_more", output)
        code, output = self._run_probe(module, "--focus", name + "_absent")
        self.assertEqual(code, 2)
        self.assertIn("No test cases selected", output)
