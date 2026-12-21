"""Feasibility: settlement evidence and phased calendar survive sync and job paths."""
from pathlib import Path
import time
import unittest
from unittest.mock import patch

from openpyxl import load_workbook
from pvsyst_auto.workflows import _study_jobs as jobs, optimize
from tests.unit.workflows import test_v079_feasibility_house as house
from tests.unit.workflows.test_v079_report_meter import comparison, settlement


class CalendarStudyTests(unittest.TestCase):
    save = house.HouseStudyTests.save

    def setUp(self):
        house.HouseStudyTests.setUp(self)
        self.root = Path(self._tmp.name).resolve() / "ws"
        # The older house fixture covers 365 days of leap year 2024.
        house.fixtures._write_pv_load_csv(self.base_csv, days=366)
        self.record["output_guards"]["csv"] = house.fingerprint(self.base_csv)
        self.save()

    def spec(self, house_source=True):
        return {
            **(self.source if house_source else {"existing_csv": self.base_csv.name, "installed_dc_kw": 120}),
            "study_name": "Calendar", "financial": {"project_life_years": 1, "capex_per_kw": 3000},
            "calendar": {"commissioning_month": "2025-01", "phases": [
                {"label": "FiT", "mode": "feed_in", "feed_in_tariff": .4, "through": "2025-06"},
                {"label": "TOU", "mode": "tou", "feed_in_tariff": .3, "import_tariff": .6,
                 "tou_periods": [{"name": "peak", "hours": [12], "export_rate": .5, "import_rate": .9}]}]},
            "meter_comparison": comparison(), "meter_settlement": settlement(),
        }

    def test_reused_sources_preview_and_publish(self):
        for use_house in (True, False):
            spec = self.spec(use_house)
            spec["report"] = {"language": "en", "output_name": f"study{use_house}.html",
                              "excel_output_name": f"study{use_house}.xlsx"}
            with patch.object(optimize, "generate_report", wraps=optimize.generate_report) as report, \
                    patch.object(optimize, "evaluate_economics", wraps=optimize.evaluate_economics) as econ:
                for dry in (True, False):
                    result = optimize.run_feasibility_study(self.cli, self.store, spec=spec, dry_run=dry, confirm=not dry)
                    self.assertEqual(econ.call_args.kwargs["calendar"], spec["calendar"])
                    for field in ("calendar", "meter_comparison", "meter_settlement"):
                        self.assertEqual(report.call_args.kwargs[field], spec[field])
                    meter = result["meter_validation"]
                    self.assertEqual(meter["comparison"]["coverage_pct"], 75)
                    self.assertEqual(meter["settlement"]["annual_savings"], 15)
                    path = self.root / "Results" / spec["report"]["excel_output_name"]
                    self.assertEqual(path.exists(), not dry)
                    if not dry:
                        self.assertEqual(meter, result["report"]["meter_validation"])
                        html = Path(result["report"]["report_path"]).read_text(encoding="utf-8")
                        self.assertIn("Meter validation", html)
                        self.assertIn("Phased TOU Period Breakdown", html)
                        wb = load_workbook(path, read_only=True)
                        try:
                            for name in ("Phase_Subtotals", "TOU_Periods", "Meter_Validation"):
                                self.assertIn(name, wb.sheetnames)
                        finally:
                            wb.close()

    def test_preflight_before_side_effects(self):
        for mix, message in (({"bess_sizing": {"bess_kwh_values": [0, 1], "catalog_bess": {}}}, "catalog_bess"),
                             ({"auto_tou_schedule": True}, "auto_tou_schedule")):
            spec = {**self.spec(), **mix, "design": {}}
            with patch.object(optimize, "simulate_design") as sim, patch.object(jobs, "submit_sim_job") as submit:
                with self.assertRaisesRegex(ValueError, message):
                    optimize.run_feasibility_study(self.cli, self.store, spec=spec, dry_run=False, confirm=True)
                with self.assertRaisesRegex(ValueError, message):
                    jobs.submit_feasibility_job(workspace=self.root, spec_dict=spec, verbose=False,
                                                force_rerun=False, runtime=None, runner=lambda: {})
                sim.assert_not_called()
                submit.assert_not_called()

    def test_background_no_report(self):
        spec = self.spec()
        job = jobs.submit_feasibility_job(workspace=self.root, spec_dict=spec, verbose=False,
            force_rerun=False, runtime=None, runner=lambda: optimize.run_feasibility_study(
                self.cli, self.store, spec=spec, dry_run=False, confirm=True))
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            item = jobs.poll_feasibility_job(self.root, job_id=job["job_id"])
            if item["job_status"] not in ("queued", "running"):
                self.assertEqual(item["job_status"], "completed", item)
                result = item["result"]
                self.assertEqual(result["house_run_binding"]["csv_name"], self.base_csv.name)
                self.assertEqual(result["meter_validation"]["comparison"]["coverage_pct"], 75)
                self.assertIsNotNone(result["economics"])
                break
            time.sleep(.02)
        else:
            self.fail("Background study did not finish")
