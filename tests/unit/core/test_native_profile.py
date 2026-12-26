"""Tests for PVsyst release profile matching, fallback warnings, and re-exported constants."""
from __future__ import annotations

from contextlib import ExitStack
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from threading import Event
import unittest

from unittest.mock import MagicMock, patch

from pvsyst_auto import validation
from pvsyst_auto.native import _winlaunch as ini, headless, profile
from pvsyst_auto.native.cli import PVsystCLI, PVsystError
from pvsyst_auto.workflows import design
from tests._fixtures import init_workspace
from tests.unit.workflows.test_design_flow import spec as valid_design_spec


@unittest.skipUnless(os.name == "nt", "Windows profile and job objects")
class WindowsSelectionTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        self.path = self.root / "PVsystCLI.ini"
        self.journal = self.path.with_suffix(".workspace-recovery")
        self.original = b"[System]\r\nDataPath=original\r\nOther=1\r\n"
        self.path.write_bytes(self.original)
        self.cancel = Event()
        self.client = PVsystCLI(sys.executable, self.root, timeout=1, queue_timeout=0, cancel_event=self.cancel)
        stack.enter_context(patch.object(ini, "_profile_ini", return_value=self.path))
        stack.enter_context(patch.object(ini, "_is_supported", return_value=True))

    def python(self, body):
        setup = "import os, subprocess, sys, time; from pathlib import Path; profile = Path(sys.argv[1]); "
        return self.client._run("-I", "-S", "-c", setup + body, str(self.path), "-w:batch", "-bpf:revision.csv")

    def test_timeout_reaps_owned_tree_and_releases_profile_to_another_process(self):
        import _winapi
        workspace = self.root / "second"
        workspace.mkdir()
        probe = """
import sys
from pathlib import Path
from pvsyst_auto.native import _winlaunch as ini
from pvsyst_auto.native.cli import PVsystCLI, PVsystError
workspace = Path(sys.argv[1])
ini._profile_ini = lambda: workspace.parent / 'PVsystCLI.ini'
ini._is_supported = lambda executable: True
client = PVsystCLI(sys.executable, workspace, timeout=3, queue_timeout=0.05)
try:
    print(client._run('-I', '-S', '-c', 'print(42)').stdout.strip())
except PVsystError:
    with ini.LaunchQueue(0).activate(), ini._profile_lock(workspace / 'PVsystCLI.ini'):
        print(client.queue.status)
"""
        def other_process():
            env = dict(os.environ, PYTHONPATH=str(Path(ini.__file__).resolve().parents[2]))
            command = [sys.executable, "-c", probe, str(workspace)]
            return subprocess.check_output(command, env=env, timeout=8, text=True).strip()

        handles = []
        stop = ini._stop_job
        def observe(job, code):
            for pid in self.path.with_suffix(".pids").read_text().split():
                handle = _winapi.OpenProcess(_winapi.SYNCHRONIZE, False, int(pid))
                self.addCleanup(ini._CloseHandle, handle)
                self.assertEqual(ini._WaitForSingleObject(handle, 0), ini._WAIT_TIMEOUT)
                handles.append(handle)
            self.assertEqual(other_process(), "queue_timeout")
            stopped = stop(job, code)
            self.assertEqual([ini._WaitForSingleObject(handle, 0) for handle in handles], [0, 0])
            return stopped

        with patch.object(ini, "_stop_job", side_effect=observe), self.assertRaises(subprocess.TimeoutExpired):
            self.python("child = subprocess.Popen([sys.executable, '-I', '-S', '-c', 'import time; time.sleep(12)']); "
                        "profile.with_suffix('.pids').write_text(f'{os.getpid()} {child.pid}'); "
                        "profile.write_bytes(profile.read_bytes().replace(b'original', b'batch')); time.sleep(12)")
        self.assertEqual([ini._WaitForSingleObject(handle, 0) for handle in handles], [0, 0])
        self.assertEqual(self.path.read_bytes(), self.original)
        self.assertFalse(self.journal.exists())
        self.assertEqual(other_process(), "42")

    def test_cancel_and_failed_resume_leave_no_pending_selection(self):
        wait = ini._WaitForSingleObject
        def cancel_running(handle, milliseconds):
            if not self.cancel.is_set():
                self.assertLessEqual(milliseconds, 200)
                self.cancel.set()
            return wait(handle, milliseconds)

        with patch.object(ini, "_ResumeThread", return_value=0xFFFFFFFF), self.assertRaisesRegex(OSError, "ResumeThread"):
            self.python("profile.unlink()")
        self.assertFalse(self.journal.exists())
        with patch.object(ini, "_WaitForSingleObject", side_effect=cancel_running), self.assertRaisesRegex(PVsystError, "Cancelled"):
            self.python("time.sleep(12)")
        self.assertEqual(self.client.queue.status, "cancelled")
        self.assertEqual(self.path.read_bytes(), self.original)
        self.assertFalse(self.journal.exists())

    def test_interrupted_restore_retries_only_unchanged_stopped_selection(self):
        native = self.original.replace(b"original", b"batch").replace(b"Other=1", b"Other=2")
        with self.path.open("rb"), self.assertRaisesRegex(PVsystError, "restore"):
            self.python(f"profile.write_bytes({native!r})")
        record = self.journal.read_bytes()
        self.assertNotIn(b"Other=", record)
        external = native.replace(b"batch", b"external")
        self.path.write_bytes(external)
        with self.assertRaisesRegex(PVsystError, "Review pending"):
            self.python("pass")
        self.assertEqual((self.path.read_bytes(), self.journal.read_bytes()), (external, record))
        self.path.write_bytes(native)
        restored = self.python("print(profile.read_bytes())").stdout.strip()
        self.assertEqual(restored, repr(self.original.replace(b"Other=1", b"Other=2")))
        self.assertFalse(self.journal.exists())

    def test_unowned_selection_or_journal_blocks_rollback(self):
        with self.assertRaisesRegex(PVsystError, "different workspace"):
            self.python("profile.write_bytes(profile.read_bytes().replace(b'original', b'external'))")
        self.assertIn(b"DataPath=external", self.path.read_bytes())
        self.assertTrue(self.journal.is_file())
        self.path.write_bytes(self.original)
        with self.assertRaisesRegex(PVsystError, "Review pending"):
            self.python("profile.with_suffix('.workspace-recovery').write_bytes(b'different owner')")
        self.assertEqual(self.journal.read_bytes(), b"different owner")

    def test_lost_owner_requires_absent_job_and_intact_unchanged_profile(self):
        with patch.object(ini, "_QueryInformationJobObject", return_value=0), self.assertRaisesRegex(PVsystError, "tree stopped"):
            self.python("pass")
        record = self.journal.read_bytes()
        owner = self.client.queue.snapshot()["attempt_id"]
        handle = ini._CreateJobObjectW(None, ini._guard._job_name(owner))
        self.assertTrue(handle)
        try:
            with self.assertRaisesRegex(PVsystError, "Review pending"):
                self.python("pass")
        finally:
            ini._CloseHandle(handle)
        for pending, current in ((self.original, self.original), (record + b"!", self.original),
                                 (record, self.original.replace(b"original", b"external"))):
            self.journal.write_bytes(pending)
            self.path.write_bytes(current)
            with self.assertRaisesRegex(PVsystError, "Review pending"):
                self.python("pass")
            self.assertEqual((self.path.read_bytes(), self.journal.read_bytes()), (current, pending))
        self.path.write_bytes(self.original)
        self.assertEqual(self.python("print(42)").stdout, "42\n")
        self.assertFalse(self.journal.exists())


class NativeProfileTests(unittest.TestCase):
    def test_verified_81_workspace_and_cli_resolve_without_warning(self):
        for raw in ("PVsyst8.1_Data", Path("C:/work/PVsyst8.1_Data"), "8.1.7", "PVsystCLI 8.1.6 (rev. 49278)"):
            matched, warning = profile.resolve_profile(raw)
            self.assertEqual(matched.family, "8.1")
            self.assertTrue(matched.verified)
            self.assertIsNone(warning)

    def test_unverified_80_and_future_versions_fallback_with_explicit_warning(self):
        p80, warn80 = profile.resolve_profile("PVsyst8.0_Data")
        self.assertEqual(p80.family, "8.0")
        self.assertFalse(p80.verified)
        self.assertIsNotNone(warn80)
        self.assertIn("8.0", warn80)

        p82, warn82 = profile.resolve_profile("PVsyst8.2_Data")
        self.assertEqual(p82.family, "8.1")
        self.assertIsNotNone(warn82)
        self.assertIn("8.2", warn82)

        p74, warn74 = profile.resolve_profile("v8.2.1")
        self.assertEqual(p74.family, "8.1")
        self.assertIsNotNone(warn74)
        self.assertIn("8.2", warn74)

    def test_custom_nonstandard_workspace_falls_back_with_warning_and_fails_basename_check(self):
        for raw in ("PVsyst8.1_Data_backup", r"C:\releases\8.1\custom", Path("C:/releases/8.1/custom")):
            matched, warn = profile.resolve_profile(raw)
            self.assertEqual(matched.family, "8.1")
            self.assertIsNotNone(warn, raw)
        self.assertFalse(profile.is_standard_workspace_basename("PVsyst8.1_Data_backup"))
        self.assertFalse(profile.is_standard_workspace_basename("PVsyst7.4_Data"))
        self.assertTrue(profile.is_standard_workspace_basename("PVsyst8.0_Data"))
        self.assertTrue(profile.is_standard_workspace_basename("PVsyst8.1_Data"))
        self.assertTrue(profile.is_standard_workspace_basename("PVsyst8.2_Data"))

    def test_backward_compatible_constants_stay_in_sync(self):
        self.assertEqual(validation.NATIVE_TEXT, profile.DEFAULT_PROFILE.native_text)
        self.assertEqual(validation.NATIVE_TEXT_OR_SEED, profile.DEFAULT_PROFILE.native_text_or_seed)
        self.assertEqual(validation.HEADLESS_RECORD_VERSION, profile.DEFAULT_PROFILE.headless_record_version)
        self.assertEqual(validation.SYNTH_VERSION, profile.DEFAULT_PROFILE.synth_version)
        self.assertEqual(design.EXPECTED_WORKSPACE_BASENAME, "PVsyst8.1_Data")
        self.assertEqual(headless.SHADING_FLAGS, dict(profile.DEFAULT_PROFILE.shading_flags))

    def test_readonly_layout_allows_pvsyst80_with_warning_and_blocks_v7_and_backup_suffix(self):
        class _Cli:
            def __init__(self, ws: Path, ver: str = "8.2.1") -> None:
                self.workspace = ws
                self._ver = ver

            def version(self, allow_window_creation=None):
                return self._ver

            def license_info(self, allow_window_creation=None):
                return {"status": "TRIAL", "remaining_executions": 0}

            def capabilities(self, allow_window_creation=None):
                return {"run-simulation": True}

            def _require(self, *args, **kwargs):
                return True

            def command_help(self, *args, **kwargs):
                return ""

            def _redact(self, text):
                return text

        with tempfile.TemporaryDirectory() as td:
            ws80 = init_workspace(Path(td) / "PVsyst8.0_Data")
            issues_80, layout_80 = design._readonly_layout(_Cli(ws80))
            self.assertEqual(issues_80, [], issues_80)
            self.assertEqual(layout_80["profile_family"], "8.0")
            self.assertTrue(layout_80["profile_warnings"])

            ws7 = init_workspace(Path(td) / "PVsyst7.4_Data")
            issues_v7, _ = design._readonly_layout(_Cli(ws7))
            self.assertTrue(any(i.get("field") == "workspace" for i in issues_v7), issues_v7)

            ws81 = init_workspace(Path(td) / "PVsyst8.1_Data")
            store = MagicMock()
            store._root.return_value = ws81 / "Projects"
            res = design._design_flow(
                _Cli(ws81, ver="PVsystCLI v8.2.1"),
                store,
                valid_design_spec(new_project="Test82.PRJ"),
                dry_run=True,
            )
            self.assertEqual(res["status"], "blocked")
            self.assertEqual(res["stage"], "native_preflight")
            self.assertTrue(any("8.2" in w for w in res["warnings"]), res["warnings"])

        issues_bad, _ = design._readonly_layout(_Cli(Path("C:/tmp/PVsyst8.1_Data_backup")))
        self.assertTrue(any(i.get("field") == "workspace" for i in issues_bad), issues_bad)


if __name__ == "__main__":
    unittest.main()
