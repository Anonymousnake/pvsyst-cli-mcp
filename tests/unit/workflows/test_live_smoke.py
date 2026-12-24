"""Offline checks for the live runner's verification decisions."""
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from scripts import live_smoke as smoke


class RoofSmokeTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.workspace = Path(temporary.name)
        self.results = self.workspace / "Results"
        self.results.mkdir()
        self.rows = [
            {"label": label, "architecture": architecture, "project": label + ".PRJ",
             "sim_status": "needs_review", "gate_eligible": True, "year1_energy_kwh": energy}
            for label, architecture, energy in zip(("Tilted", "Dome"), smoke.ROOF_ARCHITECTURES, (120.0, 150.0))
        ]

    def test_auto_roof_checks_public_handoff_even_when_native_run_succeeded(self):
        run = {
            "status": "needs_review", "operation": "engineering_house", "stage": "completed", "phase": "completed",
            "working_project": "Roof.PRJ", "working_variant": "VC1", "variant": "VC1", "year": 1990,
            "hourly_rows": 8760, "native_context": {}, "result_files": {"csv": "digest"},
            "native_consumption_verified": True, "warnings": ["MPPT-alignment trim"],
            "artifacts": {"csv": str(self.results / "Roof_house_run01.csv")},
            "metrics": {"complete_year": True, "grid_energy_kwh": 120.0, "sha256": "digest"},
            "diagnostics": {"needs_review": False, "max_severity": "low", "top_findings": []},
            "input_handoff": {"project": "Roof.PRJ", "variant": "VC1", "input_snapshot": {"variant_sha256": "digest"},
                              "status": "needs_review", "declarations": smoke.AUTO_ROOF_DECLARATIONS,
                              "missing_items": [], "review_items": [smoke.SHADING_GEOMETRY]},
        }

        def check(response):
            with patch.object(smoke, "_run_evidence", return_value=(run, True, {smoke.SHADING_GEOMETRY})), \
                    patch.object(smoke, "_valid_csv", return_value=True):
                return smoke._case_result("run_house_task.auto_layout", response, self.workspace, False)

        self.assertTrue(check(deepcopy(run))["passed"])
        for key in run["input_handoff"]:
            with self.subTest(key=key):
                response = deepcopy(run)
                del response["input_handoff"][key]
                case = check(response)
                self.assertFalse(case["passed"])
                self.assertTrue(case["native_verified"] and case["artifacts_valid"])
                self.assertIn("roof_handoff_mismatch", case["review_reasons"])
        self.assertFalse(check({**run, "warnings": []})["passed"])

    def test_workbook_checks_gross_feed_in_separately_from_net_selector_energy(self):
        from openpyxl import Workbook

        book = Workbook()
        self.addCleanup(book.close)
        book.active.title = "Assumptions"
        book.create_sheet("Cashflow")["A1"] = "=1+1"
        evidence = book.create_sheet("Selector Evidence")
        scenarios = book.create_sheet("Scenario_Compare")
        financial_rows = []
        for index, row in enumerate(self.rows, 2):
            evidence.cell(index, 1, row["label"])
            evidence.cell(index, 2, row["architecture"])
            evidence.cell(index, 12, row["year1_energy_kwh"])
            scenarios.cell(index, 2, row["label"])
            gross_kwh = row["year1_energy_kwh"] + 1.25
            financial_rows.append({"label": row["label"], "year1_energy_kwh": gross_kwh})
            scenarios.cell(index, 3, gross_kwh)
        report = {"excel_report_path": self.results / "roof.xlsx", "excel_sheets": book.sheetnames}
        book.save(report["excel_report_path"])
        self.assertTrue(smoke._valid_workbook(report, self.rows, financial_rows))
        scenarios["C3"] = scenarios["C2"].value
        book.save(report["excel_report_path"])
        self.assertFalse(smoke._valid_workbook(report, self.rows, financial_rows))
        scenarios.delete_rows(3)
        book.save(report["excel_report_path"])
        self.assertFalse(smoke._valid_workbook(report, self.rows, financial_rows))

    def test_bad_first_csv_does_not_skip_second_candidate_or_workbook(self):
        name = "compare_design_options.roof"
        response = {"comparison_table": self.rows, "status": "needs_review", "evidence_gate": {
            "candidates": [{"label": row["label"], "eligible": True} for row in self.rows]}}
        evidence = [({"status": row["sim_status"], "working_project": row["project"],
                      "metrics": {"grid_energy_kwh": row["year1_energy_kwh"]},
                      "input_handoff": {"status": "needs_review", "declarations": {}}},
                     True, set(smoke.EXPECTED_REVIEWS[name])) for row in self.rows]
        with patch.object(smoke, "_run_evidence", side_effect=evidence), \
                patch.object(smoke, "_valid_csv", side_effect=[False, True]) as validate, \
                patch.object(smoke, "_valid_workbook", return_value=True) as workbook:
            case = smoke._case_result(name, response, self.workspace, False)
        self.assertEqual([call.args[0].name for call in validate.call_args_list],
                         ["Tilted_house_run01.csv", "Dome_house_run01.csv"])
        workbook.assert_called_once()
        self.assertTrue(case["native_verified"] and case["expectations_met"])
        self.assertFalse(case["passed"] or case["artifacts_valid"])
        self.assertEqual(case["unchecked_artifacts"], [])
