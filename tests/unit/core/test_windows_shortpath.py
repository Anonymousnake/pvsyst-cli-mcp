"""Portable tests for the Windows short-path CI gate."""

from contextlib import redirect_stderr, redirect_stdout
import io
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from scripts import windows_shortpath as gate


class ShortPathTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.directory = self.root / "Long folder été"
        self.alias = self.root / "SAMPLE~1"

    def _lookup(self, returned, *, same=True, canonical=True, length=None):
        def lookup(name, buffer, size):
            self.assertEqual(name, str(self.directory))
            self.assertEqual(size, len(buffer))
            buffer.value = str(returned)
            return len(buffer.value) if length is None else length

        with patch.object(gate.ctypes, "WinDLL", create=True) as library, patch.object(Path, "samefile", return_value=same), \
                patch.object(Path, "resolve", return_value=self.directory if canonical else self.alias):
            library.return_value.GetShortPathNameW.side_effect = lookup
            return gate._short_path(self.directory)

    def test_requires_a_distinct_short_leaf_for_the_same_directory(self):
        self.assertEqual(self._lookup(self.alias), self.alias)
        for path in (self.directory, self.alias / self.directory.name, self.root / "TOOLONG~1",
                     self.root / "FOLDER", Path("SAMPLE~1")):
            with self.subTest(path=path), self.assertRaisesRegex(RuntimeError, "genuine 8.3"):
                self._lookup(path)
        with self.assertRaisesRegex(RuntimeError, "genuine 8.3"):
            self._lookup(self.alias, same=False)
        with self.assertRaisesRegex(RuntimeError, "genuine 8.3"):
            self._lookup(self.alias, canonical=False)

    def test_api_error_and_insufficient_buffer_fail_closed(self):
        for length in (0, 32768, 32769):
            with self.subTest(length=length), self.assertRaisesRegex(RuntimeError, "GetShortPathNameW"):
                self._lookup(self.alias, length=length)

    def test_unsupported_platform_or_volume_does_not_start_tests(self):
        with patch.object(sys, "argv", [str(gate.SCRIPT)]), patch.object(tempfile, "tempdir", str(self.root)), \
                patch.object(subprocess, "run") as run, redirect_stderr(io.StringIO()):
            with patch.object(sys, "platform", "linux"):
                self.assertNotEqual(gate.main(), 0)
            with patch.object(sys, "platform", "win32"), patch.object(gate, "_short_path", side_effect=RuntimeError):
                self.assertNotEqual(gate.main(), 0)
            run.assert_not_called()
        self.assertEqual(list(self.root.iterdir()), [])

    def test_parent_isolates_wheel_and_temp_environment_and_cleans_only_its_directory(self):
        self.directory.mkdir()

        def launch(command, *, cwd, env, **kwargs):
            self.assertIn("-I", command)
            self.assertIn("-B", command)
            self.assertEqual(command[-2], "--child")
            owned = Path(command[-1])
            self.assertTrue(owned.is_dir())
            self.assertEqual(owned.parent, self.root)
            self.assertIn(" ", owned.name)
            self.assertFalse(owned.name.isascii())
            self.assertEqual(cwd, self.alias)
            for key in ("TMPDIR", "TMP", "TEMP"):
                self.assertEqual(env[key], str(self.alias))
            self.assertEqual(env["PVSYST_TEST_INSTALLED"], "1")
            return subprocess.CompletedProcess(command, 0, "SAMPLE~1:2\n")

        with patch.object(tempfile, "tempdir", str(self.root)), patch.object(gate, "_short_path", return_value=self.alias), \
                patch.object(subprocess, "run", side_effect=launch) as run, redirect_stdout(io.StringIO()):
            gate._gate()
            run.assert_called_once()
        self.assertEqual(list(self.root.iterdir()), [self.directory])

    def test_missing_or_wrong_receipt_and_nonzero_child_fail_and_clean_up(self):
        for status, output in ((0, ""), (0, "SAMPLE~1:0"), (0, "OTHER~1:1"), (1, "SAMPLE~1:1")):
            child = subprocess.CompletedProcess([], status, output)
            with self.subTest(status=status, output=output), patch.object(tempfile, "tempdir", str(self.root)), \
                    patch.object(gate, "_short_path", return_value=self.alias), \
                    patch.object(subprocess, "run", return_value=child), self.assertRaisesRegex(RuntimeError, "child"):
                gate._gate()
            self.assertEqual(list(self.root.iterdir()), [])

    def test_child_rejects_tempfile_fallback_before_loading_tests(self):
        with patch.object(gate, "_short_path", return_value=self.alias), patch.object(tempfile, "tempdir", str(self.root)), \
                self.assertRaisesRegex(RuntimeError, "did not retain"):
            gate._child(self.directory)

    def test_child_checks_wheel_ownership_and_emits_the_observed_count(self):
        self.alias.mkdir()
        output = io.StringIO()
        package = SimpleNamespace(__file__=gate.SCRIPT)

        def fixture():
            with tempfile.TemporaryDirectory() as directory:
                self.assertEqual(Path(directory).parent, self.alias)

        with (
            patch.object(gate, "_short_path", return_value=self.alias),
            patch.object(Path, "cwd", return_value=self.alias),
            patch.object(tempfile, "tempdir", str(self.alias)),
            patch.dict(sys.modules, pvsyst_auto=package),
            patch.object(sys, "path", sys.path.copy()),
            patch.object(gate.metadata, "distribution") as distribution,
            patch.object(gate, "GROUPS", {"synthetic": ()}),
            patch.object(unittest.TestLoader, "loadTestsFromName") as load,
            redirect_stderr(io.StringIO()), redirect_stdout(output),
        ):
            installed = distribution.return_value
            installed.locate_file.return_value = gate.SCRIPT
            installed.files = []
            with self.assertRaisesRegex(RuntimeError, "installed wheel"):
                gate._child(self.directory)
            installed.files = ["pvsyst_auto/__init__.py"]
            installed.locate_file.return_value = Path(__file__)
            with self.assertRaisesRegex(RuntimeError, "installed wheel"):
                gate._child(self.directory)
            load.assert_not_called()
            installed.locate_file.return_value = gate.SCRIPT
            load.return_value = unittest.TestSuite([unittest.FunctionTestCase(fixture)])
            gate._child(self.directory)
        self.assertEqual(output.getvalue(), "SAMPLE~1:1\n")

    def _run(self, *functions):
        suite = unittest.TestSuite(unittest.FunctionTestCase(function) for function in functions)
        with patch.object(unittest.TestLoader, "loadTestsFromName", return_value=suite), \
                patch.object(tempfile, "tempdir", str(self.alias)), redirect_stderr(io.StringIO()):
            return gate._run_group("synthetic", self.alias)

    def test_requires_observed_fixture_not_just_temp_environment(self):
        self.alias.mkdir()

        def fixture():
            with tempfile.TemporaryDirectory() as directory:
                self.assertEqual(Path(directory).parent, self.alias)

        def bypass():
            with tempfile.TemporaryDirectory(dir=self.root) as directory:
                self.assertNotEqual(Path(directory).parent, self.alias)

        self.assertEqual(self._run(fixture), 1)
        with self.assertRaisesRegex(RuntimeError, "no fixture"):
            self._run(lambda: None)
        with self.assertRaisesRegex(RuntimeError, "no fixture"):
            self._run(bypass)

    def test_empty_skipped_and_failing_groups_never_pass(self):
        with self.assertRaisesRegex(RuntimeError, "empty"):
            self._run()
        for function in (lambda: self.skipTest("unsupported"), lambda: self.fail("failure")):
            with self.subTest(function=function), self.assertRaisesRegex(RuntimeError, "zero skips"):
                self._run(function)
