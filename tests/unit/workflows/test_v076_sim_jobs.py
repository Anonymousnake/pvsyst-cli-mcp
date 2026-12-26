"""Offline coverage for the shared simulation registry and lifecycle."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from uuid import uuid4

from pvsyst_auto.workflows import _sim_job_store as registry
from pvsyst_auto.workflows._sim_jobs import (
    house_job_targets, poll_sim_job, simulation_job_targets, submit_sim_job,
)


SIM = "pvsyst_run_simulation"
HOUSE = "pvsyst_run_house_task"


def _wait_for_job(workspace, poll, job_id, *, timeout=5, **kwargs):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        result = poll(workspace, job_id=job_id, **kwargs)
        if result["job_status"] not in registry.ACTIVE:
            return result
        time.sleep(0.01)
    raise AssertionError(f"Timed out waiting on {job_id}")


def _child_submit(workspace):
    """A second server process, with no PVsyst client or native process."""
    ready = threading.Event()

    def runner():
        ready.set()
        sys.stdin.readline()
        return {"status": "blocked"}

    result = submit_sim_job(workspace=workspace, tool_name=SIM, request_payload={"n": 1},
                            output_targets=["Results/one.csv"], runtime=None, runner=runner)
    if not ready.wait(5):
        raise AssertionError("Worker did not start")
    print(json.dumps(result), flush=True)
    record = _wait_for_job(workspace, poll_sim_job, result["job_id"], tool_name=SIM, timeout=20)
    if record["job_status"] != "completed":
        raise AssertionError(f"Unexpected job status: {record['job_status']}")


class SimJobTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.ws = Path(folder.name).resolve()

    def submit(self, runner, *, request=None, paths=None, tool=SIM):
        return submit_sim_job(workspace=self.ws, tool_name=tool, request_payload=request or {"n": 1},
                              output_targets=paths or ["Results/one.csv"], runtime=None, runner=runner)

    def poll(self, job, *, tool=SIM):
        return poll_sim_job(self.ws, tool_name=tool, job_id=job["job_id"])

    def terminal(self, job, *, tool=SIM):
        return _wait_for_job(self.ws, poll_sim_job, job["job_id"], tool_name=tool)

    def record_path(self, job):
        return self.ws / ".pvsyst_mcp_jobs" / job["job_id"] / "job.json"

    def test_simultaneous_reordered_submissions_launch_once_and_conflict(self):
        gate, started = threading.Event(), threading.Event()
        lock = threading.RLock()
        barrier = threading.Barrier(10)
        launches = []

        def runner():
            launches.append(threading.current_thread().daemon)
            with lock:
                started.set()
                gate.wait(10)
                return {"status": "needs_review"}

        def register(n):
            barrier.wait(timeout=5)
            payload = {"b": [2], "a": 1} if n % 2 else {"a": 1, "b": [2]}
            return self.submit(runner, request=payload)

        try:
            with ThreadPoolExecutor(max_workers=10) as pool:
                receipts = list(pool.map(register, range(10)))
            self.assertTrue(started.wait(3))
            self.assertEqual(len({r["job_id"] for r in receipts}), 1)
            self.assertEqual(sum(not r["deduplicated"] for r in receipts), 1)
            job = receipts[0]
            start = time.monotonic()
            self.assertEqual(self.poll(job)["job_status"], "running")
            self.assertLess(time.monotonic() - start, 1.0)
            self.assertEqual(job["poll_hint"], f"Poll with {SIM}(job_id='{job['job_id']}')")
            self.assertTrue(job["background"])
            record = json.loads(self.record_path(job).read_text())
            self.assertEqual(record["pid"], os.getpid())
            self.assertTrue(record["started_by_instance"])
            self.assertRegex(record["dedup_key"], r"^[0-9a-f]{64}$")
            self.assertNotIn("request_payload", record)
            with self.assertRaises(ValueError) as conflict:
                self.submit(runner, request={"a": 2}, paths=[self.ws / "Results" / "one.csv"])
            self.assertIn(job["job_id"], str(conflict.exception))
            self.assertIn("one.csv", str(conflict.exception))
            self.assertEqual(launches, [True])
        finally:
            gate.set()
        done = self.terminal(job)
        self.assertEqual(done["job_status"], "completed")
        self.assertEqual(done["result"]["status"], "needs_review")
        self.assertEqual(done["business_status"], "needs_review")

    def test_exception_redacted_and_terminal_jobs_release_targets(self):
        def fail():
            raise RuntimeError("bad input\nLicense key: NEVER-SAVE\npassword=NEVER-SAVE")

        first = self.submit(fail)
        failed = self.terminal(first)
        self.assertEqual(failed["job_status"], "failed")
        self.assertIn("bad input", failed["error"])
        self.assertNotIn("NEVER-SAVE", self.record_path(first).read_text())
        payload = {"status": "blocked", "token": "NEVER-SAVE", "path": Path("out"),
                   "nested": [object(), float("inf")]}
        payload["loop"] = payload
        again = self.submit(lambda: payload)
        self.assertNotEqual(again["job_id"], first["job_id"])
        result = self.terminal(again)
        self.assertEqual(result["job_status"], "completed")
        self.assertEqual(result["result"]["status"], "blocked")
        self.assertEqual(result["result"]["path"], "out")
        self.assertIsNone(result["result"]["nested"][1])
        self.assertEqual(result["result"]["loop"], "[circular reference]")
        self.assertNotIn("NEVER-SAVE", self.record_path(again).read_text())
        self.assertEqual(self.poll(first), failed)

    def test_explicit_runtime_from_outside_a_server_call(self):
        from pvsyst_auto.api.runtime import Runtime, ServerConfig, current_runtime

        before = current_runtime.get()
        runtime = Runtime(ServerConfig(workspace=self.ws))
        job = submit_sim_job(workspace=self.ws, tool_name=SIM, request_payload={"n": 1},
                             output_targets=["Results/out.csv"], runtime=runtime,
                             runner=lambda: {"bound": current_runtime.get() is runtime})
        self.assertTrue(self.terminal(job)["result"]["bound"])
        self.assertIs(current_runtime.get(), before)

    def test_orphans_are_reconciled_on_poll_and_submission_not_replayed(self):
        calls = []
        completed = self.submit(lambda: calls.append(1) or {"status": "done"})
        result = self.terminal(completed)
        record = json.loads(self.record_path(completed).read_text())
        orphans = []
        for pid, status in [(os.getpid(), "running"), (2147483647, "queued")]:
            job = {**record, "job_id": uuid4().hex, "job_status": status,
                   "started_by_instance": "old-instance", "pid": pid}
            for key in ("result", "business_status", "finished_at"):
                job.pop(key, None)
            path = self.record_path(job)
            path.parent.mkdir()
            path.write_text(json.dumps(job), encoding="utf-8")
            orphans.append(job)
        self.assertEqual(self.poll(orphans[0])["job_status"], "needs_attention")
        fresh = self.submit(lambda: calls.append(2) or {"status": "done"})
        self.assertEqual(self.terminal(fresh)["job_status"], "completed")
        self.assertEqual(json.loads(self.record_path(orphans[1]).read_text())["job_status"], "needs_attention")
        self.assertEqual(self.poll(completed), result)
        self.assertEqual(calls, [1, 2])

    def test_external_live_worker_deduplicates_and_terminal_survives_exit(self):
        command = (
            "import sys; from pathlib import Path; "
            "from tests.unit.workflows.test_v076_sim_jobs import _child_submit; "
            "_child_submit(Path(sys.argv[1]))"
        )
        with ThreadPoolExecutor(max_workers=1) as reader, subprocess.Popen(
            [sys.executable, "-c", command, str(self.ws)], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
            env={**os.environ, "PYTHONPATH": os.pathsep.join(sys.path)},
        ) as process:
            try:
                receipt = reader.submit(process.stdout.readline).result(timeout=10)
                job = json.loads(receipt)
                self.assertEqual(self.poll(job)["job_status"], "running")
                duplicate_launched = threading.Event()

                def unexpected_runner():
                    duplicate_launched.set()
                    return {}

                duplicate = self.submit(unexpected_runner)
                self.assertTrue(duplicate["deduplicated"])
                self.assertEqual(duplicate["job_id"], job["job_id"])
                with self.assertRaisesRegex(ValueError, job["job_id"]):
                    self.submit(lambda: {}, request={"n": 2})
            finally:
                process.stdin.close()
                try:
                    process.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    process.kill()
                    raise
        self.assertEqual(process.returncode, 0)
        self.assertEqual(self.poll(job)["result"]["status"], "blocked")
        self.assertFalse(duplicate_launched.is_set(), "unexpected duplicate launch")

    def test_unsafe_ids_wrong_tool_and_unsafe_paths(self):
        for value in ("", "..", "../id", r"..\id", "aa/bb", "id.json", "a:b", "NUL", "x\n", "中文", None):
            with self.subTest(value=value), self.assertRaises(ValueError):
                poll_sim_job(self.ws, tool_name=SIM, job_id=value)
        self.assertFalse((self.ws / ".pvsyst_mcp_jobs").exists())
        job = self.submit(lambda: {"status": "done"})
        self.terminal(job)
        with self.assertRaisesRegex(ValueError, "tool"):
            self.poll(job, tool=HOUSE)
        for value in ("../other.csv", "Results/../one.csv", "Results/a.csv:secret", self.ws.parent / "x.csv"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                simulation_job_targets(self.ws, {"out_csv": value})
        with self.assertRaises(ValueError):
            house_job_targets(self.ws, {"new_project": "../x.PRJ"})
        with self.assertRaises(ValueError):
            house_job_targets(self.ws, {"new_project": "x.PRJ", "delivery_zip": "../x.zip"})

    def test_reparse_point_registry_is_rejected(self):
        redirected = self.ws / "Results"
        redirected.mkdir()
        with patch.object(registry, "is_reparse_point", side_effect=lambda p: p.name == ".pvsyst_mcp_jobs"):
            with self.assertRaises(ValueError):
                self.submit(lambda: {})
        self.assertEqual(list(self.ws.iterdir()), [redirected])

    def test_exact_native_targets_and_house_retry_conflict(self):
        spec = {"new_project": "Deck.PRJ", "delivery_zip": "package.zip"}
        targets = house_job_targets(self.ws, spec)
        expected = {"projects/deck.prj", "projects/deck.vc0", "projects/deck.vc1",
                    "userdata/deck_house.pvc2", "models/deck_house.sfi", "results/deck_house_task.json",
                    "results/deck_house_run01.csv", "results/deck_house_run01.pdf", "results/package.zip"}
        self.assertCountEqual([t.lower() for t in targets], expected)
        self.assertFalse(any(t.endswith(".pdf") for t in house_job_targets(self.ws, {**spec, "report_pdf": False})))
        gate = threading.Event()
        job = self.submit(lambda: gate.wait(8) and {}, paths=targets, tool=HOUSE)
        try:
            name = "DECK_HOUSE_RUN02.csv" if os.name == "nt" else "Deck_house_run02.csv"
            other = simulation_job_targets(self.ws, {"out_csv": self.ws / "Results" / name})
            with self.assertRaisesRegex(ValueError, job["job_id"]):
                self.submit(lambda: {}, paths=other)
        finally:
            gate.set()
        self.assertEqual(self.terminal(job, tool=HOUSE)["job_status"], "completed")

    def test_batch_reserves_summary_and_explicit_hourly_outputs(self):
        batch = self.ws / "UserBatch" / "DeckParams_2.CSV"
        batch.parent.mkdir()
        batch.write_text("SIM_1;hourly.csv;1\nSIM_2;;2\n", encoding="utf-8")
        targets = simulation_job_targets(self.ws, {"batch_params": batch})
        self.assertEqual({p.lower() for p in targets}, {"userbatch/deckresults_2.csv", "userhourly/hourly.csv"})
        batch.write_text("SIM_1;../escape.csv;1\n", encoding="utf-8")
        with self.assertRaises(ValueError):
            simulation_job_targets(self.ws, {"batch_params": batch})
