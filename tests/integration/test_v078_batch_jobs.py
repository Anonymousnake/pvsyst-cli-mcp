"""Durable parametric batch sweeps without a real PVsyst license or process."""
from __future__ import annotations

import csv
from contextvars import ContextVar
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from threading import Event, RLock, Thread
import time
from types import ModuleType
import unittest
from unittest.mock import patch
from uuid import UUID, uuid4

from pvsyst_auto.native.cli import batch_summary_name
from pvsyst_auto.workflows import _batch_jobs, _sweep_cache
from pvsyst_auto.workflows._batch_jobs import TOOL_NAME, batch_job_targets, poll_batch_job
from pvsyst_auto.workflows._sim_job_store import JobStore
from pvsyst_auto.workflows.batch import poll_batch_sweep_job, run_batch_sweep


class FakeCLI:
    def __init__(self, workspace: Path):
        self.workspace = workspace
        self._lock = RLock()
        self.calls = 0
        self.entered = Event()
        self.resume = Event()
        self.resume.set()
        self.failure: Exception | None = None
        self.warn = False
        self.energy_unit = "kWh"
        self.runtime_slot: ContextVar | None = None
        self.worker_runtime = None

    def list_projects(self):
        return ["Demo.PRJ"]

    def list_variants(self, project):
        return ["VC0"]

    def license_info(self, **options):
        return {}

    def run_simulation(self, project, variant, *, batch_params, batch_rvt, **options):
        self.calls += 1
        if self.runtime_slot is not None:
            self.worker_runtime = self.runtime_slot.get(None)
        self.entered.set()
        if not self.resume.wait(timeout=5):
            raise TimeoutError("Test did not release worker")
        assert batch_rvt.read_text(encoding="utf-8").strip() == "ResultVars=E_Grid"
        with batch_params.open(encoding="utf-8-sig", newline="") as handle:
            submitted = [row for row in csv.reader(handle, delimiter=";") if row and row[0].startswith("SIM_")]
        summary = batch_params.with_name(batch_summary_name(batch_params.name))
        rows = [
            "PVsyst simulations Batch mode;;;;;",
            "Ident;Create hourly;Plane;Simul;Error;E_Grid",
            f";file;tilt;Comment;;{self.energy_unit}",
        ]
        hourly = []
        for index, (ident, hourly_name, tilt, comment) in enumerate(submitted, 1):
            warning = f"Warning: current limited at {tilt} degrees" if self.warn else ""
            echo = hourly_name or "Demo_VC0_HourlyRes.CSV"
            rows.append(f"{ident};{echo};{tilt};{comment};{warning};{100 * index}")
            if hourly_name:
                path = self.workspace / "UserHourly" / hourly_name
                path.parent.mkdir(exist_ok=True)
                path.write_text("fake hourly output", encoding="utf-8")
                hourly.append(str(path.resolve(strict=True)))
        summary.write_bytes(("\r\n".join(rows) + "\r\n").encode("utf-8-sig"))
        if self.failure:
            raise self.failure
        return {"batch_summary": str(summary), "batch_hourly": hourly, "batch_runs": len(submitted), "seconds": 1,
                "warnings": ["Warning: low operating voltage"] if self.warn else []}


class BatchJobTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.workspace = Path(temporary.name)
        self.cli = FakeCLI(self.workspace)
        self.addCleanup(self.cli.resume.set)

    def sweep(self, name, *, background=True, **overrides):
        spec = {"grid": {"plane_tilt": [20, 30]}, "result_variables": ["E_Grid"], **overrides}
        return run_batch_sweep(
            self.cli, project="Demo.PRJ", variant="VC0", sweep_name=name,
            dry_run=False, background=background, **spec,
        )

    def wait_for_job(self, job_id):
        deadline = time.monotonic() + 7
        while time.monotonic() < deadline:
            result = poll_batch_sweep_job(self.cli, job_id)
            if result["status"] != "running":
                return result
            time.sleep(0.02)
        self.fail(f"Job {job_id} never became terminal")

    def pointer(self, name):
        return self.workspace / "UserBatch" / f"{name}_job.json"

    def enable_sweep_cache(self):
        def version():
            with self.cli._lock:
                return "PVsystCLI 8.1.7 (rev. 49382)"

        self.cli.version = version
        for name, contents in {
            "Projects/Demo.PRJ": "SiteFile=Demo.SIT\nMeteoFileName=Demo.MET",
            "Projects/Demo.VC0": "NomF=Demo.PAN\nGInverter=Demo.OND",
            "Sites/Demo.SIT": "site", "Meteo/Demo.MET": "weather",
            "ComposPV/PVmodules/Demo.PAN": "module", "ComposPV/Inverters/Demo.OND": "inverter",
        }.items():
            path = self.workspace / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(contents, encoding="utf-8")
        state = TemporaryDirectory()
        self.addCleanup(state.cleanup)
        env = patch.dict(os.environ, {"PVSYST_STATE_DIR": state.name})
        env.start()
        self.addCleanup(env.stop)

    def test_auto_batch_reuses_metrics_but_honors_named_hourly_exports(self):
        self.enable_sweep_cache()
        scenarios = [{"plane_tilt": tilt} for tilt in (10, 20, 30, 40)]
        options = dict(background=None, use_cache=True, grid=None, scenarios=scenarios)
        self.cli.resume.clear()
        try:
            job_id = self.sweep("first", **options)["job_id"]
            self.assertTrue(self.cli.entered.wait(timeout=4))
            self.assertEqual(self.sweep("first", **options)["job_id"], job_id)
            queued = self.sweep("queued", **options)["job_id"]
        finally:
            self.cli.resume.set()
        first = self.wait_for_job(job_id)
        self.assertEqual(first["status"], "completed")
        self.assertEqual(first["units"], {"E_Grid": "kWh"})
        self.assertFalse(any(row["hourly_file"] for row in first["ranked_scenarios"]))
        self.assertEqual(self.wait_for_job(queued)["cache_hits"], 4)
        for name in ("first", "repeat"):
            cached = self.sweep(name, **options)
            self.assertEqual(cached["cache_hits"], 4)
            self.assertEqual(cached["units"], first["units"])
            self.assertFalse(cached["cli_invoked"])
            self.assertEqual(cached["best_scenario"], first["best_scenario"])
            self.assertEqual(cached["artifacts"], {})
        self.assertEqual(self.sweep("first", sort_descending=False, **options)["status"], "blocked")
        self.assertEqual(self.wait_for_job("first"), first)
        for invalid in ("wrong;column.csv", " leading.csv"):
            scenarios[0]["hourly_file"] = invalid
            self.assertEqual(self.sweep("invalid", **options)["status"], "blocked")
        scenarios[0]["hourly_file"] = "requested.csv"
        exported = self.wait_for_job(self.sweep("export", surrogate_top_k=1, **options)["job_id"])
        self.assertEqual(exported["status"], "completed")
        hourly = self.workspace / "UserHourly" / "requested.csv"
        self.assertEqual([Path(path).resolve(strict=True) for path in exported["artifacts"]["batch_hourly"]],
                         [hourly.resolve(strict=True)])
        self.assertTrue(hourly.is_file())

    def test_cache_binds_variant_and_external_shading_inputs(self):
        self.enable_sweep_cache()
        scene = self.workspace / "Shadings" / "Scene.SHD"
        scene.parent.mkdir()
        scene.write_text("original", encoding="utf-8")
        variant = self.workspace / "Projects" / "Demo.VC0"
        native = variant.read_text(encoding="utf-8") + "\nShdFile=Scene.SHD"
        variant.write_text(native, encoding="utf-8")
        options = dict(background=False, use_cache=True)
        self.assertEqual(self.sweep("initial", **options)["cache_stored"], 2)
        warm = self.sweep("warm", **options)
        self.assertEqual(warm["cache_hits"], 2)
        self.assertTrue(warm["cache_used"])
        self.assertFalse(warm["cli_invoked"])
        self.assertEqual(warm["best_scenario"]["id"], "SIM_2")
        self.assertEqual(warm["best_scenario"]["values"]["E_Grid"], 200)
        with patch.object(self.cli, "list_variants", return_value=["VC0", "VC1"]):
            variant.with_suffix(".VC1").write_text(native, encoding="utf-8")
            other = run_batch_sweep(self.cli, project="Demo.PRJ", variant="VC1", sweep_name="other",
                                    grid={"plane_tilt": [20, 30]}, result_variables=["E_Grid"], dry_run=False, **options)
            self.assertTrue(other.get("execution_succeeded"), other)
        (self.workspace / "ComposPV/PVmodules/Demo.PAN").write_text("updated", encoding="utf-8")
        self.assertTrue(self.sweep("changed_panel", **options)["execution_succeeded"])
        scene.write_text("changed", encoding="utf-8")
        self.assertTrue(self.sweep("changed", **options).get("execution_succeeded"))
        scene.unlink()
        for name in ("unresolved", "still_unresolved"):
            result = self.sweep(name, **options)
            self.assertTrue(result.get("execution_succeeded"))
            self.assertNotIn("cache_stored", result)

    def test_cache_rechecks_inputs_after_loading_metrics(self):
        self.enable_sweep_cache()
        options = dict(background=False, use_cache=True)
        self.sweep("original", **options)
        load = _sweep_cache.load_cached_scenario

        def change_weather(*args):
            record = load(*args)
            (self.workspace / "Meteo" / "Demo.MET").write_text("replaced", encoding="utf-8")
            return record

        with patch.object(_sweep_cache, "load_cached_scenario", side_effect=change_weather):
            result = self.sweep("race", **options)
        self.assertTrue(result.get("execution_succeeded"), result)
        self.assertEqual(self.cli.calls, 2)

    def test_untrusted_cache_records_miss_instead_of_being_ranked(self):
        self.enable_sweep_cache()
        options = dict(background=False, use_cache=True)
        self.sweep("initial", **options)
        cache_dir = _sweep_cache.get_sweep_cache_dir(self.workspace)
        record_path = next(cache_dir.glob("*.json"))
        for name, replacement in (("schema", {"schema": 999}),
                                  ("extra", {"metrics": {"E_Grid": 1, "PR": 123}}),
                                  ("overflow", {"metrics": {"E_Grid": 10 ** 400}})):
            with self.subTest(name=name):
                record = json.loads(record_path.read_text(encoding="utf-8"))
                record_path.write_text(json.dumps({**record, **replacement}), encoding="utf-8")
                self.assertTrue(self.sweep(name, **options).get("execution_succeeded"))

    def test_contradicted_warm_metrics_are_not_reused_after_a_partial_miss(self):
        self.enable_sweep_cache()
        options = dict(background=False, use_cache=True)
        self.sweep("initial", **options)
        result = self.sweep("conflict", grid={"plane_tilt": [20, 20, 40]}, **options)
        self.assertEqual(result["status"], "needs_review")
        self.assertTrue(self.sweep("recheck", **options).get("execution_succeeded"))

    def test_screened_sweeps_preserve_native_warnings_and_only_report_written_files(self):
        self.enable_sweep_cache()
        self.cli.warn = True
        for mode in ("rbf", "physics_bvh"):
            with self.subTest(mode=mode):
                result = self.sweep(mode, grid={"plane_tilt": [75, 40, 20, 30, 5, 10]}, background=None,
                                    use_cache=True, surrogate_top_k=2, surrogate_mode=mode)
                self.assertEqual(result["status"], "completed", result)
                self.assertIn("Warning: low operating voltage", result["warnings"])
                for row in result["ranked_scenarios"]:
                    warning = f"Warning: current limited at {row['parameters']['plane_tilt']:g} degrees"
                    self.assertEqual(row["warning"], warning)
                    self.assertIn(f"{row['id']}: {warning}", result["warnings"])
                # Windows runners can expose the temp directory via its 8.3 alias.
                written = {p.resolve(strict=True) for p in (self.workspace / "UserBatch").glob(f"{mode}_*")}
                self.assertTrue(written)
                self.assertEqual({Path(path).resolve(strict=True) for path in result["artifacts"].values()}, written)

    def test_sweep_does_not_rank_cached_values_in_different_units(self):
        self.enable_sweep_cache()
        options = dict(background=False, use_cache=True)
        self.sweep("small", grid={"plane_tilt": [10, 20]}, **options)
        self.cli.energy_unit = "MWh"
        self.sweep("large", grid={"plane_tilt": [30, 40]}, **options)
        result = self.sweep("joint", **options)
        self.assertTrue(result["execution_succeeded"])
        self.assertEqual(result["units"], {"E_Grid": "MWh"})
        self.assertEqual(self.sweep("joint_again", **options)["ranked_scenarios"], result["ranked_scenarios"])

    def test_sweep_cache_respects_native_log_level(self):
        self.enable_sweep_cache()
        for level in (0, 1, 2, None, 3):
            opts = dict(background=False, use_cache=True, log_level=level)
            first = self.sweep(f"level_{level}", **opts)
            self.assertTrue(first["execution_succeeded"])
            self.assertEqual(self.sweep(f"repeat_{level}", **opts)["cache_hits"], 2)
        self.assertEqual(self.sweep("invalid", background=False, use_cache=True, log_level=99)["status"], "blocked")

    def test_conflicting_results_for_identical_inputs_cannot_be_ranked_or_reused(self):
        self.enable_sweep_cache()
        for name in ("initial", "repeat"):
            result = self.sweep(name, grid={"plane_tilt": [20, 20]}, background=False, use_cache=True)
            self.assertEqual(result["status"], "needs_review")
            self.assertIsNone(result["best_scenario"])
            self.assertEqual(result["recommendation_scope"], "none")
            self.assertIn("conflicting", result["issues"][0])

    def test_sync_background_result_parity_and_both_polling_keys(self):
        direct = self.sweep("direct", background=False)
        self.assertEqual(direct["status"], "completed", direct)
        slot = ContextVar("pvsyst_server_runtime")
        runtime_module = ModuleType("pvsyst_auto.api.runtime")
        runtime_module.current_runtime = slot
        runtime = object()
        self.cli.runtime_slot = slot
        self.cli.entered.clear()
        self.cli.resume.clear()
        token = slot.set(runtime)
        try:
            with patch.dict(sys.modules, {"pvsyst_auto.api.runtime": runtime_module}):
                receipt = self.sweep("durable")
        finally:
            slot.reset(token)
        self.assertEqual(receipt["status"], "running", receipt)
        job_id = receipt["job_id"]
        self.assertEqual(UUID(job_id).hex, job_id)
        pointer = json.loads(self.pointer("durable").read_text(encoding="utf-8"))
        self.assertEqual(pointer["schema"], 3)
        for key in ("job_id", "project", "variant", "sweep_name", "scenario_count", "artifacts", "warnings"):
            self.assertEqual(pointer[key], receipt[key], key)
        try:
            self.assertTrue(self.cli.entered.wait(timeout=4))
            self.assertIs(self.cli.worker_runtime, runtime)
            for lookup in (job_id, "durable"):
                pending = poll_batch_job(self.workspace, lookup)
                self.assertEqual(pending["status"], "running")
                self.assertEqual(pending["job_status"], "running")
                self.assertEqual(pending["job_id"], job_id)
                self.assertEqual(pending["sweep_name"], "durable")
        finally:
            self.cli.resume.set()
        completed = self.wait_for_job(job_id)
        self.assertEqual(completed["job_status"], "completed", completed)
        self.assertEqual(completed, self.wait_for_job("durable"))
        for key in ("status", "stage", "planned_scenarios", "ranked_scenarios", "best_scenario",
                    "issues", "warnings", "native_consumption_verified", "recommendation_scope"):
            self.assertEqual(completed[key], direct[key], key)

    def test_worker_exception_is_failed_even_when_summary_exists(self):
        self.cli.failure = RuntimeError("unexpected PVsyst worker exception")
        receipt = self.sweep("broken")
        result = self.wait_for_job(receipt["job_id"])
        self.assertTrue((self.workspace / "UserBatch" / "broken_BatchResults.CSV").is_file())
        self.assertEqual(result, self.wait_for_job("broken"))
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["job_status"], "failed")
        self.assertIn("unexpected PVsyst worker exception", result["error"])
        self.assertEqual(result["issues"], [result["error"]])
        self.assertFalse(result["native_consumption_verified"])

    def test_active_dedup_and_collisions_do_not_write_conflicting_artifacts(self):
        self.cli.resume.clear()
        scenarios = [{"plane_tilt": 20, "hourly_file": "shared.CSV"}]
        arguments = {"grid": None, "scenarios": scenarios}
        receipt = self.sweep("active", **arguments)
        try:
            self.assertTrue(self.cli.entered.wait(timeout=4))
            duplicate = self.sweep("active", **arguments)
            self.assertTrue(duplicate["deduplicated"], duplicate)
            self.assertEqual(duplicate["job_id"], receipt["job_id"])
            pointer_before = self.pointer("active").read_bytes()
            changed = self.sweep("active", grid={"plane_tilt": [40]})
            overlap = self.sweep("other", **arguments)
            for result in (changed, overlap):
                self.assertEqual(result["status"], "blocked", result)
                self.assertIn("conflicts with active job", result["issues"][0])
            self.assertEqual(self.pointer("active").read_bytes(), pointer_before)
            self.assertEqual(list((self.workspace / "UserBatch").glob("other*")), [])
            store = JobStore(self.workspace)
            with store.locked():
                record = store.read(receipt["job_id"])
            self.assertEqual({target.lower() for target in record["output_targets"]}, {
                "userbatch/active_job.json", "userbatch/active_batchparams.csv",
                "userbatch/active_batchresults.csv", "userbatch/active_batchvariables.rvt",
                "userhourly/shared.csv",
            })
        finally:
            self.cli.resume.set()
        self.assertEqual(self.wait_for_job(receipt["job_id"])["status"], "completed")
        self.assertEqual(self.cli.calls, 1)

    def test_racing_deduplicated_caller_can_poll_by_name_immediately(self):
        first_publishing = Event()
        allow_first_publish = Event()
        receipts = []
        real_publish = _batch_jobs.publish_new
        first = Thread(target=lambda: receipts.append(self.sweep("race")))

        def pause_first(path, data):
            if not first_publishing.is_set():
                first_publishing.set()
                if not allow_first_publish.wait(timeout=5):
                    raise TimeoutError("Test did not release pointer publication")
            real_publish(path, data)

        with patch.object(_batch_jobs, "publish_new", side_effect=pause_first):
            first.start()
            try:
                self.assertTrue(first_publishing.wait(timeout=4))
                duplicate = self.sweep("race")
                self.assertTrue(duplicate["deduplicated"], duplicate)
                alias = poll_batch_job(self.workspace, "race")
                self.assertEqual(alias["job_id"], duplicate["job_id"])
                self.assertIn(alias["job_status"], {"queued", "running"})
            finally:
                allow_first_publish.set()
                first.join(timeout=6)
        self.assertFalse(first.is_alive())
        self.assertEqual(receipts[0]["job_id"], duplicate["job_id"])
        self.assertEqual(self.wait_for_job("race")["status"], "completed")
        self.assertEqual(self.cli.calls, 1)

    def test_stale_job_needs_attention_without_resuming(self):
        job_id = uuid4().hex
        pointer = self.pointer("stale")
        pointer.parent.mkdir()
        pointer.write_text(json.dumps({"schema": 3, "job_id": job_id, "sweep_name": "stale"}), encoding="utf-8")
        store = JobStore(self.workspace)
        with store.locked(create=True):
            (store.folder / job_id).mkdir()
            store.save({
                "job_id": job_id, "tool_name": TOOL_NAME, "job_status": "running",
                "pid": os.getpid(), "started_by_instance": "previous-instance",
                "output_targets": ["UserBatch/stale_job.json"],
            })
        result = poll_batch_job(self.workspace, "stale")
        self.assertEqual(result["status"], "needs_attention", result)
        self.assertEqual(result["job_status"], "needs_attention")
        self.assertFalse(result["native_consumption_verified"])
        self.assertEqual(result, poll_batch_job(self.workspace, job_id))
        self.assertEqual(self.cli.calls, 0)
        with store.locked():
            self.assertEqual(store.read(job_id)["job_status"], "needs_attention")

    def test_legacy_schema_two_and_unknown_name(self):
        legacy = self.pointer("legacy")
        legacy.parent.mkdir()
        final = {"status": "completed", "ranked_scenarios": [{"id": "SIM_1", "rank": 1}]}
        legacy.write_text(json.dumps({"schema": 2, "result": final}), encoding="utf-8")
        self.assertEqual(poll_batch_job(self.workspace, "legacy"), final)
        legacy.write_text(json.dumps({"schema": 2, "result": None}), encoding="utf-8")
        self.assertEqual(poll_batch_job(self.workspace, "legacy")["status"], "unknown")
        # DOS device words are legal sweep stems because artifacts add a suffix.
        self.pointer("CON").write_text(json.dumps({"schema": 2, "result": final}), encoding="utf-8")
        self.assertEqual(poll_batch_job(self.workspace, "CON"), final)
        missing = poll_batch_job(self.workspace, "noSuchSweep")
        self.assertEqual(missing["status"], "not_found")
        self.assertTrue(missing["issues"])

    def test_targets_reject_escaping_hourly_names(self):
        folder = self.workspace / "UserBatch"
        with self.assertRaises(ValueError):
            batch_job_targets(
                self.workspace, sweep_name="demo", params_path=folder / "demo_BatchParams.CSV",
                summary_path=folder / "demo_BatchResults.CSV", rvt_path=folder / "demo_BatchVariables.RVT",
                job_meta_path=self.pointer("demo"), hourly_csv_names=["../bad.csv"],
            )


if __name__ == "__main__":
    unittest.main()
