"""Field evidence is consistent across the report and engineering delivery formats."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock

from openpyxl import Workbook, load_workbook

from pvsyst_auto.contracts.reporting import ReportFinancialModel
from pvsyst_auto.workflows.excel_report import publish_staged_report_files

from pvsyst_auto.workflows._handover_documents import engineering_documents
from pvsyst_auto.workflows._report_meter import (
    append_meter_validation_sheet, build_meter_report_bundle, render_meter_report_html,
)
from pvsyst_auto.workflows.report import generate_report
from tests.unit.workflows.test_report import _write_report_csv


def comparison():
    return {"meter_comparison": {"status": "ok", "boundary": "grid_ac", "paired_intervals": 3,
            "expected_intervals": 4, "coverage_fraction": 0.75, "meter": {"meter_id": "=<grid>"},
            "metrics": {"meter_kwh": 30, "bias_kwh": -1, "rmse_kwh": 2},
            "seasonal_bias": [{"season": "winter", "signed_bias_pct": -8.25,
                               "raw": "sensitive"}]}}


def settlement():
    return {"currency": "CNY", "meter_settlement": {"status": "ok", "meter_id": "grid",
            "tariff_version": "T1", "monthly": [{"start": "2025-01-01", "end_exclusive": "2025-02-01",
            "total_savings": 15, "scenarios": {"no_storage": {"peak_kw": 22, "total_charge": 40},
            "solar_charge": {"peak_kw": 17, "total_charge": 35}, "grid_enabled": {"peak_kw": 12,
            "total_charge": 25}}}], "period_totals": {"total_charges": {"no_storage": 40,
            "solar_charge": 35, "grid_enabled": 25}, "total_savings": 15}}}


class MeterReportTests(unittest.TestCase):
    def docs(self, result):
        return {name: json.loads(value) for name, value in engineering_documents(
            Mock(), {"design_digest": "abc"}, result, {}, [], {}).items()}

    def test_report_parity(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            results = root / "Results"
            results.mkdir()
            csv = _write_report_csv(results / "meter.csv")
            for lang, title in (("en", "Meter validation"), ("zh", "电表验证")):
                with self.subTest(language=lang):
                    report = generate_report(workspace=root, scenarios=[{"label": "PV", "csv_name": csv.name,
                        "installed_dc_kw": 100}], title="PV", output_name=f"{lang}.html",
                        excel_output_name=f"{lang}.xlsx", language=lang, dry_run=False, plotlyjs="cdn",
                        meter_comparison=comparison(), meter_settlement=settlement())
                    projected = report["meter_validation"]
                    self.assertEqual(report["meter_validation_status"], "assessed")
                    self.assertEqual(projected["comparison"]["coverage_pct"], 75)
                    self.assertEqual(projected["comparison"]["excluded_intervals"], 1)
                    self.assertEqual(projected["comparison"]["signed_bias_pct"], -10)
                    self.assertEqual(projected["comparison"]["nrmse_pct"], 20)
                    self.assertEqual(projected["settlement"]["peak_demand_after_kw"], 12)
                    self.assertEqual(projected["settlement"]["annual_savings"], 15)
                    html = Path(report["report_path"]).read_text(encoding="utf-8")
                    for needle in [title, "=&lt;grid&gt;", "winter", "-8.25", "2025-01-01", "assessed", "T1"]:
                        self.assertIn(needle, html)
                    wb = load_workbook(report["excel_report_path"])
                    try:
                        ws = wb["Meter_Validation"]
                        cells = [c for row in ws for c in row]
                        for needle in ("=<grid>", "winter", -8.25, "2025-01-01", "assessed", "T1", 12, 15):
                            self.assertIn(needle, [c.value for c in cells])
                        self.assertFalse(any(c.data_type == "f" for c in cells))
                    finally:
                        wb.close()
                    docs = self.docs(report)
                    self.assertEqual(projected, docs["engineering/meter_validation.json"]["meter_validation"])
                    self.assertEqual(projected, docs["engineering/summary.json"]["engineering_summary"]["meter_validation"])
                    self.assertNotIn("sensitive", str(projected))

    def test_no_pairs_and_boundary_mismatch_are_not_accuracy(self):
        no_pairs = {"boundary": "ac_meter", "expected_intervals": 6, "paired_intervals": 0,
                    "signed_bias_pct": 0, "nrmse_pct": 0}
        bundle = build_meter_report_bundle(meter_comparison=no_pairs)
        self.assertEqual(bundle.overall_status, "not_assessed")
        self.assertIsNone(bundle.comparison.signed_bias_pct)
        self.assertIsNone(bundle.comparison.nrmse_pct)
        self.assertIn("No usable paired intervals; field accuracy not assessed", render_meter_report_html(bundle))
        for scope in ("inverter", "subarray"):
            bundle = build_meter_report_bundle(meter_comparison={**no_pairs, "meter_scope": scope},
                                               meter_settlement=settlement())
            self.assertEqual(bundle.overall_status, "blocked")
            self.assertIsNone(bundle.comparison.signed_bias_pct)
            self.assertIn("scope mismatch", bundle.comparison.reason.lower())
        blocked = build_meter_report_bundle(meter_comparison={"status": "blocked", **comparison()})
        self.assertEqual(blocked.overall_status, "blocked")

    def test_direct_summaries_and_legacy_native_output(self):
        raw = {"mode": "comparison", "rows": 5, "summary": {"E_Grid": {
            "paired_samples": 4, "paired_coverage": 0.8, "paired_relative_change_pct": -2}}}
        panel = build_meter_report_bundle(meter_comparison=raw).comparison
        self.assertEqual((panel.meter_boundary, panel.matched_intervals, panel.signed_bias_pct), ("grid_ac", 4, -2))
        self.assertEqual(build_meter_report_bundle(meter_settlement={}).overall_status, "not_assessed")
        self.assertEqual(build_meter_report_bundle(meter_settlement={"error": "Tariff mismatch"}).overall_status, "blocked")
        self.assertNotIn("engineering/meter_validation.json", self.docs({}))

    def test_monthly_staging_and_absent_legacy_sheets(self):
        kwargs = dict(title="Monthly", language="en", primary={}, parsed_scenarios=[], econ_result=None,
                      financial=None, financial_model=ReportFinancialModel(is_monthly_calendar=True))
        bundle = build_meter_report_bundle(meter_comparison={"meter_scope": {"kind": "ac_meter", "id": "M1"},
                                                             "matched_intervals": 2})
        self.assertEqual(bundle.comparison.meter_id, "M1")
        direct = self.docs({"meter_validation": bundle.comparison.to_dict()})
        self.assertEqual(direct["engineering/meter_validation.json"]["meter_validation"], bundle.to_dict())
        native = {"physical_coverage": {"kind": "project", "id": "project-not-a-meter"}, "paired_intervals": 2,
                  "boundary": "grid_ac"}
        self.assertIsNone(build_meter_report_bundle(meter_comparison=native).comparison.meter_id)
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name, meter in (("legacy", None), ("field", bundle)):
                out = root / f"{name}.xlsx"
                meta = publish_staged_report_files(html_doc="PV", html_path=root / f"{name}.html",
                    excel_path=out, overwrite=False, excel_kwargs=kwargs, meter_bundle=meter)
                wb = load_workbook(out)
                try:
                    self.assertIn("Monthly_Schedule", wb.sheetnames)
                    self.assertEqual(wb.sheetnames, meta["excel_sheets"])
                    self.assertEqual("Meter_Validation" in wb.sheetnames, meter is not None)
                finally:
                    wb.close()

    def test_not_assessed_and_blocked_status_parity(self):
        for comparison_data in ({"matched_intervals": 0}, {"status": "blocked", "reason": "scope mismatch"}):
            bundle = build_meter_report_bundle(meter_comparison=comparison_data)
            html = render_meter_report_html(bundle, language="en")
            wb = Workbook()
            try:
                append_meter_validation_sheet(wb, bundle, language="en")
                values = [c.value for row in wb["Meter_Validation"] for c in row]
                for item in (bundle.overall_status, bundle.comparison.reason):
                    self.assertIn(item, values)
                    self.assertIn(item, html)
                handover = self.docs({"meter_comparison": comparison_data})
                self.assertEqual(handover["engineering/meter_validation.json"]["meter_validation"], bundle.to_dict())
            finally:
                wb.close()

    def test_handover_redacts_host_locations(self):
        data = {"meter_boundary": "ac_meter", "meter_id": "C:/private/meter.csv", "matched_intervals": 4,
                "monthly_bias": [{"month": 1, "bias_pct": 3, "token": "do-not-disclose"}]}
        docs = self.docs({"meter_comparison": data})
        value = docs["engineering/meter_validation.json"]["meter_validation"]
        self.assertEqual(value["comparison"]["meter_id"], "[location omitted]")
        self.assertNotIn("do-not-disclose", str(value))
