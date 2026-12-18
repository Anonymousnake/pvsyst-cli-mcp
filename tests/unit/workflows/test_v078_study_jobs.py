"""Offline registry and public wrapper coverage; no simulator, Rust, or network."""
from __future__ import annotations

import json
from pathlib import Path
import tempfile
from threading import Event
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from pvsyst_auto.api import engineering, storage
from pvsyst_auto.contracts.jobs import BackgroundJobUnsupportedError
from pvsyst_auto.workflows import _study_jobs as jobs


def model(data):
    return SimpleNamespace(model_dump=lambda **_: data)


def stage2():
    return {"verify_top_k": 2, "dry_run": False, "confirm": True,
            "bess_kwh_values": [0, 26, 61], "pcs_kw_values": [0.01, 12.5],
            "verify_config": {"project": "Site.PRJ", "source_variant": "VC0",
                              "variant_prefix": "VD", "battery_unit_kwh": 10, "series_count": 2,
                              "battery_file_name": "Pack.BTR"}}


class StudyJobTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.ws = Path(folder.name).resolve()
        self.gate = Event()
        self.active = []
        self.addCleanup(self.finish)
        self.client = SimpleNamespace(workspace=self.ws)
        for module in (engineering, storage):
            p_cli = patch.object(module, "cli", return_value=self.client)
            p_cli.start()
            self.addCleanup(p_cli.stop)
            p_store = patch.object(module, "variant_store", return_value=object())
            p_store.start()
            self.addCleanup(p_store.stop)

    def finish(self):
        self.gate.set()
        for poll, job in self.active:
            self.terminal(poll, job)

    def terminal(self, poll, job):
        deadline = time.monotonic() + 6
        while time.monotonic() < deadline:
            value = poll(self.ws, job_id=job["job_id"])
            if value["job_status"] not in ("running", "queued"):
                return value
            time.sleep(0.01)
        self.fail(f"Job {job['job_id']} did not finish")

    def track(self, poll, job):
        self.active.append((poll, job))
        return job

    def worker(self, *args, **kwargs):
        if not self.gate.wait(15):
            raise AssertionError("test gate timed out")
        return {"status": "needs_review", "metric": 17}

    def feas(self, spec, runner=None):
        receipt = jobs.submit_feasibility_job(workspace=self.ws, spec_dict=spec,
            verbose=False, force_rerun=False, runtime=None, runner=runner or self.worker)
        return self.track(jobs.poll_feasibility_job, receipt)

    def bess(self, payload):
        receipt = jobs.submit_bess_job(workspace=self.ws, request_payload=payload,
                                       runtime=None, runner=self.worker)
        return self.track(jobs.poll_bess_job, receipt)

    def test_feasibility_public_wrapper_parity_dedup_poll(self):
        spec = model({"study_name": "Coast", "existing_csv": "a.csv", "installed_dc_kw": 10})
        call = engineering.pvsyst_run_feasibility_study
        kwargs = dict(spec=spec, dry_run=False, confirm=True, verbose=True, force_rerun=True)
        with patch("pvsyst_auto.workflows.optimize.run_feasibility_study", side_effect=self.worker) as run:
            first = self.track(jobs.poll_feasibility_job, call(background=True, **kwargs))
            duplicate = call(background=True, **kwargs)
            self.assertTrue(duplicate["deduplicated"])
            self.assertEqual(duplicate["job_id"], first["job_id"])
            self.gate.set()
            self.terminal(jobs.poll_feasibility_job, first)
            done = call(job_id=first["job_id"])
            self.assertEqual(done["business_status"], "needs_review")
            self.assertEqual(run.call_count, 1)
            self.assertEqual(done["result"], call(**kwargs))

    def test_report_design_and_component_conflicts(self):
        original = {"study_name": "A", "design": {"new_project": "N.PRJ", "year": 2025},
                    "synthesize_components": [{"component_type": "PAN", "new_name": "X.PAN"}],
                    "report": {"output_name": "R.html", "excel_output_name": "E.xlsx",
                               "interactive_3d_name": "View.html"}}
        self.feas(original)
        for change in ({"report": {"output_name": "R.html"}},
                       {"report": {"output_name": "View.html"}},
                       {"report": {"output_name": "Other.html", "excel_output_name": "E.xlsx"}},
                       {"design": {"new_project": "N.PRJ", "year": 2026}},
                       {"synthesize_components": original["synthesize_components"]}):
            with self.subTest(change=change), self.assertRaisesRegex(ValueError, "conflict"):
                self.feas({"study_name": "B", **change})

    def test_default_report_components_weather_and_project_targets(self):
        spec = {"study_name": " A ", "report": {"language": "zh"},
                "synthesize_components": [{"component_type": k, "new_name": f"T.{k}"}
                                          for k in ("PAN", "OND", "BTR")],
                "design": {"new_project": "N.PRJ", "year": 2025, "weather": {"mode": "open_meteo"}}}
        targets = {p.lower() for p in jobs.feasibility_job_targets(self.ws, spec).targets}
        needed = {"results/a_feasibility.html", "projects/n.prj", "projects/n.vc0", "projects/n.vc1",
                  "models/n_annual_2025.sfi", "results/n_annual_2025.csv", "results/n_annual_2025.pdf",
                  "results/n_annual_2025.json", "meteo/n.met", "sites/n.sit", "meteo/n_import.csv",
                  "meteo/n_monthly.csv", "meteo/n_openmeteo.csv", "results/n_weather.json",
                  "compospv/pvmodules/t.pan", "compospv/inverters/t.ond", "compospv/batteries/t.btr",
                  "results/t.pan.sources.json", "results/t.ond.sources.json", "results/t.btr.sources.json"}
        self.assertFalse(needed - targets, needed - targets)

    def test_reject_dynamic_before_registration(self):
        for spec in ({"design": {"iteration": {}}}, {"design": {"zones": []}},
                     {"design": {"variant_policy": "independent",
                                 "ground_layout": {"sub_orientations": [{}] * 9}}},
                     {"pareto": {}}, {"tmy_synthesis": {}}, {"ageing_years": [1, 10]}):
            with self.subTest(spec=spec), self.assertRaises(BackgroundJobUnsupportedError):
                self.feas(spec)
        self.assertFalse((self.ws / ".pvsyst_mcp_jobs").exists())

    def test_stage1_public_wrapper_readonly_baseline_and_dedup(self):
        call = storage.pvsyst_optimize_bess_sizing
        kwargs = dict(baseline_csv="base.csv", installed_dc_kw=10, bess_kwh_values=[10],
                      pcs_kw_values=[5], tariff=model({}), financial=model({}))
        with patch.object(storage, "resolve_lazy_attr", return_value=self.worker):
            first = self.track(jobs.poll_bess_job, call(background=True, **kwargs))
            duplicate = call(background=True, **kwargs)
            other = self.track(jobs.poll_bess_job, call(background=True, **{**kwargs, "pcs_kw_values": [9]}))
            self.assertEqual(first["job_id"], duplicate["job_id"])
            self.assertTrue(duplicate["deduplicated"])
            self.assertNotEqual(first["job_id"], other["job_id"])
            record = json.loads((self.ws / ".pvsyst_mcp_jobs" / first["job_id"] / "job.json").read_text())
            self.assertEqual(record["output_targets"], [])
            self.assertRegex(record["dedup_key"], r"^[a-f0-9]{64}$")
            self.gate.set()
            self.terminal(jobs.poll_bess_job, first)
            self.assertEqual(call(job_id=first["job_id"])["result"], call(**kwargs))

    def test_stage2_exact_native_names_and_cross_tool_project_conflict(self):
        p = stage2()
        paths = {s.lower() for s in jobs.bess_job_targets(self.ws, p).targets}
        csvs = {f"results/vd{i}_{e}kwh_{kw}kw.csv" for i in (1, 2) for e in (20, 60) for kw in (0, 12)}
        self.assertEqual(paths, csvs | {"projects/site.prj", "projects/site.vd1", "projects/site.vd2",
                                        "models/vd_bess_verify.sfi"})
        self.bess(p)
        for cfg in ({"project": "Different.PRJ"}, {"variant_prefix": "VE"}):
            with self.subTest(cfg=cfg), self.assertRaisesRegex(ValueError, "conflict"):
                self.bess({**p, "verify_config": {**p["verify_config"], **cfg}})
        with self.assertRaisesRegex(ValueError, "conflict"):
            self.feas({"study_name": "Study", "bess_sizing": p})

    def test_stage2_public_wrapper_conflict_and_dry_run(self):
        call = storage.pvsyst_optimize_bess_sizing
        p = stage2()
        kwargs = {**p, "verify_config": model(p["verify_config"]), "baseline_csv": "a.csv",
                  "tariff": model({}), "financial": model({}), "installed_dc_kw": 10}
        with patch.object(storage, "resolve_lazy_attr", return_value=self.worker):
            with self.assertRaisesRegex(ValueError, "dry_run=false"):
                call(**{**kwargs, "dry_run": True}, background=True)
            self.track(jobs.poll_bess_job, call(background=True, **kwargs))
            with self.assertRaisesRegex(ValueError, "conflict"):
                call(background=True, **{**kwargs, "baseline_csv": "b.csv"})

    def test_stage2_fail_closed(self):
        p = stage2()
        for changes, err in (({"verify_config": None}, ValueError), ({"dry_run": True}, ValueError),
                             ({"confirm": False}, ValueError), ({"catalog_bess": {}}, BackgroundJobUnsupportedError),
                             ({"verify_config": {**p["verify_config"], "variant_prefix": None}},
                              BackgroundJobUnsupportedError)):
            with self.subTest(changes=changes), self.assertRaises(err):
                self.bess({**p, **changes})

    def test_job_id_exclusivity_and_worker_failure(self):
        with self.assertRaisesRegex(ValueError, "only job_id"):
            engineering.pvsyst_run_feasibility_study(job_id="a", verbose=True)
        with self.assertRaisesRegex(ValueError, "only job_id"):
            storage.pvsyst_optimize_bess_sizing(job_id="b", verify_top_k=1)
        fail = Mock(side_effect=RuntimeError("native refused"))
        job = self.feas({"study_name": "Failed", "existing_csv": "a.csv"}, fail)
        done = self.terminal(jobs.poll_feasibility_job, job)
        self.assertEqual(done["job_status"], "failed")
        self.assertIn("native refused", done["error"])
        self.assertNotIn("result", done)
