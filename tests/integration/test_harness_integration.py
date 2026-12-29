"""Real subprocess, checkout, and isolated architecture-gate controls."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stderr
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
from threading import Barrier
import unittest
from unittest.mock import patch

from scripts import arch_report, run_tests
from tests.support.workspace import fixture_policy
from tests.support.native_fixtures import results_csv, write_native_inputs
from tests.support.workspace import seed_checkout, temporary_workspace


ROOT = Path(__file__).resolve().parents[2]


class FixtureIntegrationTests(unittest.TestCase):
    def test_native_input_bindings_and_missing_dependencies(self):
        with temporary_workspace() as workspace:
            project = write_native_inputs(workspace)
            self.assertIn("Variant=Demo.VC0", project.read_text(encoding="utf-8"))
            for suffix in (".VC0", ".SIT", ".MET", ".PAN", ".OND", ".SFI"):
                self.assertTrue(project.with_suffix(suffix).is_file())
            self.assertNotIn("viWindVel", project.with_suffix(".SFI").read_text(encoding="utf-8"))
        for fault, missing in (("missing_sfi", ".SFI"), ("missing_component", ".PAN")):
            with self.subTest(fault=fault), temporary_workspace() as workspace:
                project = write_native_inputs(workspace, fault=fault)
                self.assertFalse(project.with_suffix(missing).exists())
        with temporary_workspace() as workspace:
            project = write_native_inputs(workspace, wind=True, fault="duplicate_wind")
            channels = project.with_suffix(".SFI").read_text(encoding="utf-8").splitlines()
            self.assertEqual(channels.count("viWindVel"), 2)

    def test_parallel_fake_cli_workspaces_preserve_paths_and_exit_status(self):
        modes = ("success", "error", "timeout")
        ready = Barrier(len(modes), timeout=10)

        def exercise(mode):
            with temporary_workspace() as workspace:
                marker = workspace.write_text("same name.txt", mode)
                workspace.write_text("native/Demo.SFI", "viE_Grid\nviIL_Imax\nviIL_Pmax\nviWindVel\n")
                output = workspace.root / "native/results.csv"
                label = f'{marker} "A" & field ±1'
                command = ("-S", "-m", "tests.support.fake_cli", "--mode", mode, "--label", label)
                ready.wait()
                if mode == "timeout":
                    with self.assertRaises(subprocess.TimeoutExpired):
                        workspace.run_python(*command, timeout=0.4)
                else:
                    result = workspace.run_python(*command)
                    self.assertEqual(result.returncode, 7 if mode == "error" else 0, result.stderr)
                    if mode == "error":
                        self.assertIn("Synthetic process failure", result.stderr)
                    else:
                        report = json.loads(result.stdout)
                        self.assertEqual(report["label"], label)
                        self.assertEqual(report["channels"].count("viWindVel"), 1)
                        self.assertEqual(output.read_text(encoding="utf-8"), results_csv(wind=True))
                self.assertEqual(output.exists(), mode == "success")
                self.assertEqual(marker.read_text(encoding="utf-8"), mode)
                return workspace.root

        with ThreadPoolExecutor(max_workers=len(modes)) as pool:
            roots = set(pool.map(exercise, modes))
        self.assertEqual(len(roots), len(modes))
        for root in roots:
            self.assertIn(" ", root.name)
            self.assertFalse(root.exists())


class RunnerIntegrationTests(unittest.TestCase):
    def setUp(self):
        workspace_context = temporary_workspace()
        self.workspace = workspace_context.__enter__()
        self.addCleanup(workspace_context.__exit__, None, None, None)
        self.repo = seed_checkout(self.workspace)

    def _run_checkout(self, suite: str) -> tuple[int, str]:
        self.workspace.write_text("checkout/tests/live/__init__.py", "raise AssertionError('live package imported')\n")
        self.workspace.write_text("checkout/tests/live/test_forbidden.py", "raise AssertionError('live imported')\n")
        output = io.StringIO()
        with patch.dict(sys.modules), patch.dict(sys.path_importer_cache), patch.object(run_tests, "REPO", self.repo):
            for name in tuple(sys.modules):
                if name == "tests" or name.startswith("tests."):
                    del sys.modules[name]
            with patch.object(sys, "path", [str(self.repo), *sys.path]), redirect_stderr(output):
                code = run_tests.main(["--suite", suite, "-v"])
            self.assertNotIn("tests.live", sys.modules)
        return code, output.getvalue()

    def test_unit_runs_same_basename_in_distinct_packages_exactly_once(self):
        for group in ("left", "right"):
            self.workspace.write_text(f"checkout/tests/unit/{group}/__init__.py", "")
            self.workspace.write_text(f"checkout/tests/unit/{group}/test_shared.py", """
from pathlib import Path
import unittest

class Probe(unittest.TestCase):
    def test_shared(self):
        self.assertEqual(__package__.split('.')[-1], Path(__file__).parent.name)
        with Path(__file__).with_suffix('.ran').open('x', encoding='utf-8') as marker:
            marker.write(self.id())
""")
        self.workspace.write_text("checkout/tests/integration/test_forbidden.py", "raise AssertionError('integration')\n")
        code, output = self._run_checkout("unit")
        self.assertEqual(code, 0, output)
        for group in ("left", "right"):
            marker = self.repo / "tests/unit" / group / "test_shared.ran"
            self.assertEqual(marker.read_text(encoding="utf-8"), f"tests.unit.{group}.test_shared.Probe.test_shared")
        self.assertIn("Ran 2 tests", output)

    def test_integration_from_unrelated_cwd_uses_checkout_not_installed_code(self):
        self.assertIn(" ", str(self.repo))
        for name in ("run_tests.py", "test_tiers.py"):
            source = (run_tests.REPO / "scripts" / name).read_text(encoding="utf-8")
            self.workspace.write_text(f"checkout/scripts/{name}", source)
        self.workspace.write_text("checkout/src/sample_source.py", "VALUE = 'from checkout'\n")
        self.workspace.write_text("checkout/tests/unit/test_forbidden.py", "raise AssertionError('unit imported')\n")
        self.workspace.write_text("checkout/tests/live/__init__.py", "raise AssertionError('live package imported')\n")
        self.workspace.write_text("checkout/tests/live/test_forbidden.py", "raise AssertionError('live imported')\n")
        self.workspace.write_text("checkout/tests/integration/nested/__init__.py", "")
        self.workspace.write_text("checkout/tests/integration/nested/test_route.py", """
from pathlib import Path
import tempfile
import unittest
import sample_source

class Routing(unittest.TestCase):
    def test_local(self):
        self.assertEqual(sample_source.VALUE, 'from checkout')
        self.assertTrue(Path.home().is_relative_to(Path.cwd()))
        self.assertTrue(Path(tempfile.gettempdir()).is_relative_to(Path.cwd()))
""")
        result = self.workspace.run_python("-I", "-S", self.repo / "scripts/run_tests.py", "--suite", "integration", "-v")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("integration=1", result.stderr)
        self.assertIn("test_local", result.stderr)
        self.assertIn("Ran 1 test", result.stderr)

    def test_all_runs_both_offline_tiers_and_propagates_failure(self):
        self.workspace.write_text("checkout/tests/unit/test_first.py", """
import unittest

class First(unittest.TestCase):
    def test_pass(self):
        self.assertEqual(self.id(), 'tests.unit.test_first.First.test_pass')
""")
        self.workspace.write_text("checkout/tests/integration/nested/__init__.py", "")
        self.workspace.write_text("checkout/tests/integration/nested/test_second.py", """
import unittest

class Second(unittest.TestCase):
    def test_fail(self):
        self.fail('synthetic assertion')
""")
        code, output = self._run_checkout("all")
        self.assertEqual(code, 1, output)
        self.assertIn("unit=1, integration=1", output)
        self.assertIn("test_pass", output)
        self.assertIn("synthetic assertion", output)
        self.assertIn("tests.integration.nested.test_second", output)
        self.assertIn("Ran 2 tests", output)

    def test_nested_import_error_aborts_before_running_any_cases(self):
        self.workspace.write_text("checkout/tests/unit/test_first.py", """
import unittest

class First(unittest.TestCase):
    def test_wait_for_discovery(self):
        self.fail('partial suite ran')
""")
        self.workspace.write_text("checkout/tests/unit/zzz/__init__.py", "")
        self.workspace.write_text("checkout/tests/unit/zzz/test_broken.py", "raise ImportError('synthetic import error')\n")
        code, output = self._run_checkout("unit")
        self.assertEqual(code, 2, output)
        self.assertIn("Discovery error", output)
        self.assertIn("ImportError: synthetic import error", output)
        self.assertNotIn("partial suite ran", output)


def codes(report, severity="error"):
    return {item["code"] for item in report["findings"] if item["severity"] == severity}


class ArchitectureCliIntegrationTests(unittest.TestCase):
    def test_registry_missing_extra_duplicate_unknown_malformed_and_cli(self):
        policy = arch_report.load_policy()
        tools = [{"name": name, "inputSchema": {"type": "object"}} for name in policy["mcp"]["tools"]]
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            fixture_policy(policy, root)
            service = root / "src/pvsyst_auto/service.py"
            service.parent.mkdir(parents=True)
            service.write_text("", encoding="utf-8")
            (root / "tools.json").write_text(json.dumps({"tools": tools[:-1]}), encoding="utf-8")
            process = subprocess.run(
                [sys.executable, "-I", "-S", str(ROOT / "scripts/arch_report.py"), "--root", str(root), "--json",
                 "--mcp-json", "tools.json"],
                cwd=root, capture_output=True, text=True, check=False,
            )
            self.assertIn(process.returncode, (0, 1), process.stderr)
            result = json.loads(process.stdout)
            self.assertEqual(process.returncode, int(bool(result["errors"])))
            self.assertEqual(codes(result), {"mcp-registry"})
