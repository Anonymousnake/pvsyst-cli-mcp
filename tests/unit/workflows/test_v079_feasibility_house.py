"""Offline feasibility coverage for a completed native house run."""
from __future__ import annotations

import json
from pathlib import Path
from threading import Event
import time
import unittest
from unittest.mock import patch

from pvsyst_auto.results import fingerprint
from pvsyst_auto.project.synthesize import synthesize_project_and_variant
from pvsyst_auto.workflows import _study_jobs as jobs
from pvsyst_auto.workflows import optimize
from pvsyst_auto.workflows._feasibility_house import resolve_feasibility_house_source
from tests.unit.workflows import test_optimize as fixtures
from tests.unit.workflows.test_v078_study_jobs import stage2


def completed_study(workspace, job):
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        item = jobs.poll_feasibility_job(workspace, job_id=job["job_id"])
        if item["job_status"] == "completed":
            return item["result"]
        if item["job_status"] not in ("queued", "running"):
            raise AssertionError(item)
        time.sleep(.02)
    raise AssertionError("Background study did not finish")


class HouseStudyTests(unittest.TestCase):
    def setUp(self, *, days=365):
        fixtures.FeasibilityStudyTests.setUp(self, days=days)
        self.manifest = self.root / "Results" / "BessOpt_house_task.json"
        self.record = {"status": "completed", "phase": "completed", "native_consumption_verified": True,
                       "request": {"new_project": "BessOpt.PRJ"}, "variant": "VC0",
                       "metrics": {"installed_dc_kw": 120}, "artifacts": {"csv": str(self.base_csv)},
                       "runs": [{"csv": self.base_csv.name, "status": "returned"}],
                       "output_guards": {"csv": fingerprint(self.base_csv)},
                       "coordinate_frame": {"input_frame": "ENU", "scene_frame": "ENU", "turn_enu_deg": 0,
                                            "source": "test"},
                       "auto_layout_summary": {"count": 1}, "geometry_audit": {"source": "test"},
                       "geometry": {"tables": [{"name": "Roof", "corners_m": [[0, 0, 0], [4, 0, 0],
                                                                              [4, 2, 1], [0, 2, 1]]}]}}
        self.save()
        self.source = {"house_run_manifest": self.manifest.name}
        data = synthesize_project_and_variant(None, project_comment="BessOpt", variant_comment="Base",
            pan_name="Test.PAN", ond_name="Test.OND", n_mod_serie=24, n_string_ch=8,
            n_inverter=2, n_inv_mppt=4, independent_mppt=True, pnom_ac_in_mppt=25.0,
            tilt_deg=30.0, azimuth_deg=0.0)
        self.store.create_project("BessOpt.PRJ", data["prj_text"], {"VC0": data["vc0_text"]})

    def save(self):
        self.manifest.write_text(json.dumps(self.record), encoding="utf-8")

    def resolve(self, **spec):
        return resolve_feasibility_house_source(self.root, {**self.source, **spec})

    def test_selectors_and_binding(self):
        for spec in ({}, {"existing_csv": "base.csv", "design": {"year": 2024}},
                     {**self.source, "design": {}}, {**self.source, "existing_csv": "base.csv"}):
            with self.subTest(spec=spec), self.assertRaisesRegex(ValueError, "exactly one"):
                resolve_feasibility_house_source(self.root, spec)
        result = self.resolve(existing_variant="vc0", existing_project="BessOpt.PRJ", installed_dc_kw=120)
        self.assertEqual(result["csv_path"], self.base_csv.resolve())
        # Mixed-case / resolved-workspace absolute artifact paths must also bind cleanly (e.g. Windows 8.3 short paths).
        self.assertEqual(resolve_feasibility_house_source(self.root.resolve(), {**self.source})["csv_path"],
                         self.base_csv.resolve())
        self.assertEqual(result["house_metadata"], {k: self.record[k] for k in
                         ("coordinate_frame", "geometry_audit", "auto_layout_summary")})
        for fields in ({"existing_project": "Other.PRJ"}, {"existing_variant": "VC2"}, {"installed_dc_kw": 119}):
            with self.subTest(fields=fields), self.assertRaisesRegex(ValueError, "mismatch"):
                self.resolve(**fields)

    def test_reject_incomplete_unverified_missing_or_unsafe(self):
        for field, bad in (("status", "running"), ("status", "failed"), ("phase", "initialized"), ("native_consumption_verified", 1)):
            original = self.record[field]
            self.record[field] = bad
            self.save()
            with self.subTest(field=field, bad=bad), self.assertRaises(ValueError):
                self.resolve()
            self.record[field] = original
        self.record["status"] = "needs_review"
        self.save()
        bound = self.resolve()
        self.assertEqual(bound["house_metadata"].get("house_status"), "needs_review")
        self.record["status"] = "completed"
        self.save()
        for name in ("../" + self.manifest.name, "Results/" + self.manifest.name, "not_a_house.json"):
            with self.subTest(name=name), self.assertRaises(ValueError):
                self.resolve(house_run_manifest=name)
            with self.assertRaises(ValueError):
                jobs.feasibility_job_targets(self.root, {"house_run_manifest": name})
        self.record["artifacts"]["csv"] = "../" + self.base_csv.name
        self.save()
        with self.assertRaises(ValueError):
            self.resolve()
        self.record["artifacts"]["csv"] = self.base_csv.name
        self.save()
        self.base_csv.write_bytes(b"changed after the native run")
        with self.assertRaisesRegex(ValueError, "output guard"):
            self.resolve()
        self.base_csv.unlink()
        with self.assertRaises(FileNotFoundError):
            self.resolve()

    def test_linked_artifacts_are_rejected(self):
        alias = self.manifest.with_name("other_house_task.json")
        try:
            alias.symlink_to(self.manifest)
        except OSError as exc:
            self.skipTest(f"Symlink creation unavailable: {exc}")
        with self.assertRaises(ValueError):
            self.resolve(house_run_manifest=alias.name)
        linked = self.base_csv.with_name("alias.csv")
        linked.symlink_to(self.base_csv)
        self.record.update(artifacts={"csv": linked.name}, runs=[])
        self.save()
        with self.assertRaises(ValueError):
            self.resolve()

    def test_round_trip(self):
        spec = fixtures.FeasibilityStudyTests._sample_spec(self)
        del spec["installed_dc_kw"], spec["existing_csv"]
        spec.update(self.source)
        spec["report"].update(excel_output_name="House.xlsx", interactive_3d_name="Roof.html")
        paths = [self.root / "Results" / spec["report"][key]
                 for key in ("output_name", "excel_output_name", "interactive_3d_name")]
        with patch.object(optimize, "generate_report", wraps=optimize.generate_report) as report:
            for dry in (True, False):
                result = optimize.run_feasibility_study(self.cli, self.store, spec=spec, dry_run=dry, confirm=not dry)
                self.assertEqual(result["house_run_binding"]["csv_name"], self.base_csv.name)
                self.assertEqual(result["executive_summary"]["installed_dc_kw"], 120)
                sim = next(s for s in result["stages"] if s["stage"] == "simulation")
                self.assertEqual((sim["status"], sim["project"], sim["variant"]),
                                 ("reused_house_run", "BessOpt.PRJ", "VC0"))
                self.assertIsNotNone(result["diagnostics"])
                self.assertIsNotNone(result["economics"])
                self.assertIsNotNone(result["bess_optimization"])
                self.assertEqual(result["tou_schedule"]["planned_cycles_count"], 2)
                self.assertEqual(report.call_args.kwargs["house_run_manifest"], self.manifest.name)
                for path in paths:
                    self.assertEqual(path.is_file(), not dry, path)

    def test_background_shared_report_conflict(self):
        spec = {**self.source, "study_name": "Study", "report": {"output_name": "shared.html"}}
        plan = jobs.feasibility_job_targets(self.root, spec)
        self.assertEqual({t.lower() for t in plan.targets}, {"results/shared.html"})
        combined = jobs.feasibility_job_targets(self.root, {**spec, "bess_sizing": stage2(),
            "synthesize_components": [{"component_type": "BTR", "new_name": "Pack.BTR"}]})
        self.assertTrue({"results/vd1_60kwh_12kw.csv", "compospv/batteries/pack.btr"} <=
                        {t.lower() for t in combined.targets})
        gate = Event()

        def worker():
            if not gate.wait(10):
                raise AssertionError("Timed out waiting for test")
            return optimize.run_feasibility_study(self.cli, self.store, spec=spec, dry_run=False, confirm=True)

        def submit(payload):
            return jobs.submit_feasibility_job(workspace=self.root, spec_dict=payload, verbose=False,
                                              force_rerun=False, runtime=None, runner=worker)
        job = submit(spec)
        try:
            with self.assertRaisesRegex(ValueError, "conflict"):
                submit({**spec, "study_name": "Another"})
        finally:
            gate.set()
        result = completed_study(self.root, job)
        self.assertEqual(result["house_run_binding"]["csv_name"], self.base_csv.name)
        self.assertTrue((self.root / "Results" / "shared.html").is_file())

