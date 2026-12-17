"""Regression tests for v0.77.0 unified financial report model, HTML & Excel parity."""
from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path
import tempfile
import unittest

from openpyxl import load_workbook

from pvsyst_auto.workflows.report import generate_report


def _write_full_year_csv(path: Path, *, scale: float = 1.0, pr: float = 0.82) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [
        "PVSYST 8.1.7",
        "date;GlobInc;EArray;E_Grid;PR",
        ";W/m2;kWh;kWh;ratio",
    ]
    start = datetime(2024, 1, 1, 0, 0)
    for h in range(8760):
        dt = start + timedelta(hours=h)
        day = 8 <= dt.hour < 16
        ghi = 500.0 if day else 0.0
        earr = 11.0 * scale if day else 0.0
        egrid = 10.0 * scale if day else 0.0
        pr_str = f"{pr:.3f}" if day else ""
        lines.append(f"{dt.strftime('%d/%m/%y %H:%M')};{ghi:.1f};{earr:.2f};{egrid:.2f};{pr_str}")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


class V077ReportFinanceTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        (self.root / "Results").mkdir(parents=True, exist_ok=True)

    def tearDown(self):
        self._tmp.cleanup()

    def test_monthly_calendar_phased_html_and_excel_parity(self):
        base_csv = _write_full_year_csv(self.root / "Results" / "base.csv", scale=1.0)
        exp_csv = _write_full_year_csv(self.root / "Results" / "exp.csv", scale=1.25)
        calendar = {
            "commissioning_month": "2026-07",
            "end_month": "2036-03",
            "discounting": "month_end",
            "phases": [
                {"label": "FiT_2033", "through": "2033-12", "mode": "feed_in", "feed_in_tariff": 3.0},
                {"label": "Post_FiT", "mode": "self_consumption_flat", "import_tariff": 1.6, "feed_in_tariff": 0.4, "self_consumption_ratio": 0.8},
            ],
        }
        res = generate_report(
            workspace=self.root,
            title="HK Phased Calendar Report",
            output_name="phased.html",
            excel_output_name="phased.xlsx",
            language="en",
            scenarios=[
                {"label": "Expanded", "csv_name": exp_csv.name, "installed_dc_kw": 25.0, "capex_total": 180000.0, "compare_to": "Baseline", "reference_ghi_kwh_m2": 1460.0},
                {"label": "Baseline", "csv_name": base_csv.name, "installed_dc_kw": 20.0, "capex_total": 140000.0, "reference_ghi_kwh_m2": 1460.0},
            ],
            financial={"currency": "HKD", "discount_rate_pct": 6.0, "opex_fixed_annual": 2000.0, "upfront_opex": 5000.0},
            calendar=calendar,
        )
        self.assertTrue(res["is_monthly_calendar"])
        html_text = Path(res["report_path"]).read_text(encoding="utf-8")
        # Both phases, commissioning/end months, and break-even section rendered
        self.assertIn("FiT_2033", html_text)
        self.assertIn("Post_FiT", html_text)
        self.assertIn("2026-07", html_text)
        self.assertIn("2036-03", html_text)
        self.assertIn("Break-Even CAPEX", html_text)
        # Year-0 cumulative cashflow starts at -(CAPEX + upfront_opex) = -185000 and -145000
        self.assertIn("-185000", html_text)
        self.assertIn("-145000", html_text)
        # Excel workbook matches monthly evaluator-derived sheets
        wb = load_workbook(res["excel_report_path"], data_only=False)
        self.assertEqual(wb.sheetnames, ["Monthly_Schedule", "Phase_Subtotals", "Break_Even", "Scenario_Compare"])
        ws_comp = wb["Scenario_Compare"]
        # Expanded is ranked #1 (row 2), Baseline is row 3; Expanded's Baseline column must be "Baseline"
        rows = {ws_comp.cell(r, 2).value: r for r in range(2, ws_comp.max_row + 1)}
        self.assertEqual(ws_comp.cell(rows["Expanded"], 10).value, "Baseline")
        self.assertIsNotNone(ws_comp.cell(rows["Expanded"], 9).value)

    def test_bess_verified_selected_and_withheld_and_red_scenario_parity(self):
        good_csv = _write_full_year_csv(self.root / "Results" / "good.csv", scale=1.5, pr=0.82)
        bad_csv = _write_full_year_csv(self.root / "Results" / "bad.csv", scale=0.8, pr=0.15)
        bess_diff = {
            "best": {"label": "Screen_500kWh", "accounting_breakdown": {"pvsyst_native_pv_only": {"year1_gross_benefit": 99999.0, "npv": 888888.0}}},
            "candidates": [
                {"label": "Screen_500kWh", "strategy": "tou", "bess_kwh": 500, "pcs_kw": 250, "npv": 888888.0, "accounting_breakdown": {"pvsyst_native_pv_only": {"year1_gross_benefit": 99999.0, "npv": 888888.0}}},
                {"label": "Verified_200kWh", "strategy": "tou", "bess_kwh": 200, "pcs_kw": 100, "npv": 321000.0, "accounting_breakdown": {"pvsyst_native_pv_only": {"year1_gross_benefit": 45678.0, "npv": 321000.0}}},
            ],
            "recommendation": {
                "scope": "verified",
                "metric_source": "calculated_from_native_csv",
                "selected": {"label": "Verified_200kWh", "npv": 321000.0},
            },
        }
        res = generate_report(
            workspace=self.root,
            title="Verified BESS & Red Scenario",
            output_name="bess_red.html",
            excel_output_name="bess_red.xlsx",
            language="en",
            scenarios=[
                {"label": "Good", "csv_name": good_csv.name, "installed_dc_kw": 20.0, "capex_total": 100000.0},
                {"label": "BadPR", "csv_name": bad_csv.name, "installed_dc_kw": 20.0, "capex_total": 90000.0},
            ],
            financial={"currency": "USD", "discount_rate_pct": 6.0, "upfront_opex": 2500.0},
            tariff={"mode": "feed_in", "feed_in_tariff": 0.5},
            bess_optimization=bess_diff,
        )
        html_text = Path(res["report_path"]).read_text(encoding="utf-8")
        # Verified recommendation shown instead of screening best (45,678 not 99,999)
        self.assertIn("Verified_200kWh", html_text)
        self.assertIn("45,678", html_text)
        self.assertNotIn("99,999", html_text)
        # Non-primary red scenario masked in BOTH HTML and Excel
        self.assertIn("BLOCKED", html_text)
        wb = load_workbook(res["excel_report_path"], data_only=False)
        ws_comp = wb[wb.sheetnames[3]]
        rows = {ws_comp.cell(r, 2).value: r for r in range(2, ws_comp.max_row + 1) if ws_comp.cell(r, 2).value}
        self.assertEqual(ws_comp.cell(rows["BadPR"], 1).value, "BLOCKED")
        self.assertIsInstance(ws_comp.cell(rows["Good"], 6).value, (int, float))

        # Withheld BESS must suppress screening accounting breakdown
        bess_withheld = {
            **bess_diff,
            "recommendation": {"scope": "withheld", "selected": None, "reason": "no_comparable_storage"},
        }
        res_w = generate_report(
            workspace=self.root,
            title="Withheld BESS",
            output_name="bess_withheld.html",
            language="en",
            scenarios=[{"label": "Good", "csv_name": good_csv.name, "installed_dc_kw": 20.0, "capex_total": 100000.0}],
            financial={"currency": "USD", "discount_rate_pct": 6.0},
            tariff={"mode": "feed_in", "feed_in_tariff": 0.5},
            bess_optimization=bess_withheld,
        )
        html_w = Path(res_w["report_path"]).read_text(encoding="utf-8")
        self.assertIn("withheld", html_w.lower())
        self.assertNotIn("99,999", html_w)


if __name__ == "__main__":
    unittest.main()
