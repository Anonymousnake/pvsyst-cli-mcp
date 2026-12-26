"""Deterministic offline regressions for the 0.76.1 concurrency fixes."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, nullcontext
import errno
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import pvsyst_auto
from pvsyst_auto import _accel
from pvsyst_auto.native import _winlaunch as win
from pvsyst_auto.native.cli import PVsystCLI, PVsystError
from pvsyst_auto.workflows import _sim_job_store as registry
from pvsyst_auto.workflows import batch, excel_report as reports
from pvsyst_auto.workflows._sim_jobs import poll_sim_job, submit_sim_job
from tests.unit.workflows.test_v076_sim_jobs import _wait_for_job


class HardeningTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.ws = Path(temp.name).resolve()

    def test_batch_starting_poll_worker_error_and_failed_persistence(self):
        cli = Mock(workspace=self.ws, _lock=threading.RLock())
        cli.list_projects.return_value = ["Demo.PRJ"]
        cli.list_variants.return_value = ["VC0"]
        cli.license_info.return_value = {}
        started_evt = threading.Event()
        release_evt = threading.Event()

        def fail_run(*args, **kwargs):
            started_evt.set()
            release_evt.wait(timeout=5)
            raise RuntimeError("unexpected worker failure")

        cli.run_simulation.side_effect = fail_run
        with patch.object(batch, "_inspect_variant_mppt_ratio", return_value=1):
            receipt = batch.run_batch_sweep(cli, project="Demo.PRJ", variant="VC0", sweep_name="sweep",
                                            grid={"plane_tilt": [20]}, dry_run=False, background=True)
            self.assertEqual(receipt["status"], "running", receipt)
            self.assertTrue(started_evt.wait(timeout=5))
            mid_uuid = batch.poll_batch_sweep_job(cli, receipt["job_id"])
            mid_alias = batch.poll_batch_sweep_job(cli, "sweep")
            self.assertEqual(mid_uuid["status"], "running")
            self.assertEqual(mid_alias["status"], "running")
            release_evt.set()
            deadline = time.monotonic() + 5
            result = {}
            while time.monotonic() < deadline:
                result = batch.poll_batch_sweep_job(cli, "sweep")
                if result.get("status") != "running":
                    break
                time.sleep(0.02)
        self.assertEqual(result["status"], "failed", result)
        self.assertEqual(result["job_status"], "failed")
        self.assertTrue(any("unexpected worker failure" in str(item) for item in result["issues"]), result)

    def test_corrupt_sibling_isolated_but_direct_read_fails(self):
        store = registry.JobStore(self.ws)
        with store.locked(create=True):
            for name in ("bad", "invalid.name", "broken"):
                folder = store.folder / name
                folder.mkdir()
                (folder / "job.json").write_text(
                    '{"job_id":"broken","job_status":[]}' if name == "broken" else "{",
                    encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "Unreadable"):
                store.read("bad")
        with self.assertLogs(registry.__name__, "WARNING"):
            job = submit_sim_job(workspace=self.ws, tool_name="test", request_payload={},
                                 output_targets=["Results/file.csv"], runtime=None, runner=lambda: {})
        result = _wait_for_job(self.ws, poll_sim_job, job["job_id"], tool_name="test")
        self.assertEqual(result["job_status"], "completed")
        with store.locked():
            record = store.read(job["job_id"])
            self.assertIn("pid_start_ns", record)
            if os.name == "nt" or sys.platform.startswith("linux"):
                self.assertIsInstance(record["pid_start_ns"], int)

    def test_instance_and_pid_reuse_even_with_live_thread(self):
        store = registry.JobStore(self.ws)
        with store.locked(create=True), patch.object(registry, "_pid_start_ns", return_value=234):
            for name, instance, start, status in (
                ("old", "different", 234, "needs_attention"),
                ("reused", registry._INSTANCE, 123, "needs_attention"),
                ("legacy", registry._INSTANCE, None, "running"),
            ):
                (store.folder / name).mkdir()
                record = dict(job_id=name, job_status="running", tool_name="test", output_targets=[],
                              started_by_instance=instance, pid=os.getpid())
                if start is not None:
                    record["pid_start_ns"] = start
                store.save(record)
                with patch.dict(registry._LIVE, {(self.ws, name): threading.current_thread()}):
                    self.assertEqual(store.read(name)["job_status"], status)
            self.assertFalse(registry._pid_alive(os.getpid(), 123))

    def test_cancel_during_workspace_acquire_releases_without_launch(self):
        event = threading.Event()
        cli = PVsystCLI(sys.executable, self.ws, cancel_event=event)
        mutex = Mock()

        def acquire(*, blocking=True, timeout=None):
            if not blocking:
                return False
            event.set()
            return True

        mutex.acquire.side_effect = acquire
        cli._lock.mutex = mutex
        with patch.object(win, "run") as launch, patch("subprocess.run") as other:
            with self.assertRaisesRegex(PVsystError, "Cancelled"):
                cli._run("help")
            launch.assert_not_called()
            other.assert_not_called()
        mutex.release.assert_called_once()
        self.assertEqual(cli.queue.status, "cancelled")

    def test_cancel_during_profile_acquire_releases_without_launch(self):
        event = threading.Event()
        kernel = Mock()
        kernel.CreateMutexW.return_value = 42

        def wait(handle, timeout):
            event.set()
            return 0

        kernel.WaitForSingleObject.side_effect = wait
        queue = win.LaunchQueue(cancel_event=event)
        launch = Mock()
        with patch.object(win.ctypes, "WinDLL", return_value=kernel, create=True):
            with self.assertRaisesRegex(win.WorkspaceSettingsError, "Cancelled"):
                with queue.activate(), win._profile_lock(self.ws / "mock.ini"):
                    launch()
        launch.assert_not_called()
        kernel.ReleaseMutex.assert_called_once_with(42)
        kernel.CloseHandle.assert_called_once_with(42)
        self.assertEqual(queue.status, "cancelled")

    def test_concurrent_attempt_snapshots_are_immutable_and_local(self):
        queue = win.LaunchQueue(timeout=0)
        barrier = threading.Barrier(2)

        def run(fail):
            with self.assertRaises(win.WorkspaceSettingsError) if fail else nullcontext():
                with queue.activate() as attempt:
                    attempt.protection = str(fail)
                    barrier.wait(timeout=5)
                    attempt.wait_for(lambda _: not fail, "workspace")
            barrier.wait(timeout=5)
            return queue.snapshot()

        with ThreadPoolExecutor(max_workers=2) as pool:
            good, bad = pool.map(run, [False, True])
        self.assertNotEqual(good["attempt_id"], bad["attempt_id"])
        self.assertEqual((good["status"], bad["status"]), ("finished", "queue_timeout"))
        self.assertEqual((good["protection"], bad["protection"]), ("False", "True"))
        with self.assertRaises(TypeError):
            good["status"] = "corrupt"

    def test_job_stop_requires_termination_and_no_active_descendants(self):
        def query(handle, kind, info, size, returned):
            info._obj.active = next(counts)
            return True

        counts = iter([0, 0, 1, 0])
        with (patch.object(win, "_TerminateJobObject", return_value=False) as terminate,
              patch.object(win, "_QueryInformationJobObject", side_effect=query) as accounting,
              patch.object(win.time, "sleep") as sleep):
            self.assertFalse(win._stop_job(42, 1))
            accounting.assert_called_once()
            terminate.return_value = True
            self.assertTrue(win._stop_job(42, 1))
            sleep.assert_called_once()
            counts = iter([0, 1])
            with patch.object(win.time, "monotonic", side_effect=[0, 3]):
                self.assertFalse(win._stop_job(42, 1))

    def test_job_stop_rejects_unsignaled_or_unaccounted_descendants(self):
        def query(handle, kind, info, size, returned):
            info._obj.total, info._obj.active = next(counts)
            return True

        with (patch.object(win, "_TerminateJobObject", return_value=True),
              patch.object(win, "_QueryInformationJobObject", side_effect=query),
              patch.object(win, "_job_members", return_value=[11, 12]),
              patch.object(win, "_WaitForSingleObject", side_effect=[0, 258, 0, 0])):
            counts = iter([(2, 2)])
            self.assertFalse(win._stop_job(42, 1))
            counts = iter([(2, 2), (3, 0)])
            self.assertFalse(win._stop_job(42, 1))

    def test_rust_fallback_serializes_cold_load(self):
        barrier = threading.Barrier(8)
        core = SimpleNamespace(__version__=_accel.EXPECTED_RUST_CORE_VERSION)

        def fallback():
            time.sleep(0.03)
            return core, None

        def cold(_):
            barrier.wait(timeout=5)
            return _accel.require_rust_core()

        with (patch.object(_accel, "_RUST_CORE", None),
              patch.object(pvsyst_auto, "_core_rs", SimpleNamespace(__version__="old"), create=True),
              patch.object(_accel, "_load_installed_core_rs", side_effect=fallback) as loader,
              ThreadPoolExecutor(max_workers=8) as pool):
            self.assertTrue(all(value is core for value in pool.map(cold, range(8))))
            loader.assert_called_once()

    def test_independent_directories_publish_concurrently(self):
        held = threading.Event()
        release = threading.Event()
        original = reports._publish_no_clobber

        def commit(src, dst):
            if dst.parent.name == "first":
                held.set()
                release.wait(10)
            return original(src, dst)

        def publish(name):
            reports.publish_staged_report_files(html_doc=name, html_path=self.ws / name / "r.html",
                                                excel_path=None, overwrite=False)

        with (patch.object(reports, "_publish_no_clobber", side_effect=commit),
              ThreadPoolExecutor(max_workers=2) as pool):
            first = pool.submit(publish, "first")
            try:
                self.assertTrue(held.wait(5))
                pool.submit(publish, "second").result(timeout=3)
                self.assertTrue(reports._dir_lock(self.ws / "first").locked())
            finally:
                release.set()
            first.result(timeout=3)

    def test_paired_publish_locks_both_directories_in_order(self):
        acquired = []

        @contextmanager
        def file_lock(path):
            self.assertTrue(reports._dir_lock(path).locked())
            acquired.append(path)
            yield

        with (patch.object(reports, "_file_publish_lock", file_lock),
              patch.object(reports, "generate_excel_workbook", return_value={})):
            reports.publish_staged_report_files(html_doc="test", html_path=self.ws / "z" / "file.html",
                                                excel_path=self.ws / "a" / "report.xlsx", overwrite=True)
        self.assertEqual(acquired, [self.ws / "a", self.ws / "z"])

    def test_permanent_windows_file_lock_failure_is_not_retried(self):
        crt = Mock()
        crt.locking.side_effect = OSError(errno.EBADF, "bad handle")
        with (patch.dict(sys.modules, {"msvcrt": crt}),
              patch.object(reports.os, "name", "nt"),
              patch.object(reports.time, "sleep", side_effect=AssertionError("unexpected retry")),
              self.assertRaisesRegex(OSError, "bad handle")):
            with reports._file_publish_lock(self.ws):
                self.fail("entered without a lock")
        crt.locking.assert_called_once()

    def test_live_resources_skip_files_removed_after_enumeration(self):
        import json
        from pvsyst_auto.api.context import register_guidance

        resources = {}

        def resource(uri, **kwargs):
            return lambda fn: resources.setdefault(uri, fn)

        server = Mock()
        server.resource.side_effect = resource
        runtime = SimpleNamespace(config=SimpleNamespace(workspace=self.ws))
        register_guidance(server, runtime=runtime)
        folder = self.ws / "Results"
        folder.mkdir()
        stale, keep = folder / "gone.html", folder / "keep.html"
        preview = '<div id="view3d"></div><script>render3D()</script>'
        keep.write_text(preview, encoding="utf-8")
        original = Path.iterdir

        def entries(path):
            return iter([stale, keep]) if path == folder else original(path)

        with patch.object(Path, "iterdir", entries):
            files = json.loads(resources["pvsyst://workspace/results"]())["files"]
            self.assertEqual([item["name"] for item in files], ["keep.html"])
            self.assertEqual(resources["ui://pvsyst/preview/latest"](), preview)
