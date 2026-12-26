"""Unit tests for v0.86.0 calendar-aware phased BESS sizing and feasibility study integration."""
from __future__ import annotations

from pathlib import Path
import tempfile
import unittest
from types import SimpleNamespace

from pvsyst_auto.workflows.bess_optimize import optimize_bess_sizing
from pvsyst_auto.workflows.optimize import run_feasibility_study
from tests.unit.workflows.test_v085_calendar_bankable import _write_pv_and_load_csvs


class CalendarBessSizingTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.workspace = Path(tmp.name)
        loads = [140.0 if 10 <= hour <= 21 else 40.0 for hour in range(24)]
        pv, load = _write_pv_and_load_csvs(self.workspace, peak_irradiance=600, peak_kw=90, hourly_load=loads)
        self.inputs = dict(installed_dc_kw=100, financial=self._financial(), calendar=self._calendar(load))
        self.sizing = dict(bess_kwh_values=[0, 100], pcs_kw_values=[50], strategies=["tou_arbitrage"])
        self.pv = pv

    def _calendar(self, load_csv: str) -> dict:
        return {
            "commissioning_month": "2027-01",
            "load_profile_csv": load_csv,
            "demand_charge": {"billing_mode": "demand", "demand_rate_per_kw_month": 35.0},
            "phases": [
                {"label": "FiT", "through": "2031-12", "mode": "feed_in", "feed_in_tariff": 0.22},
                {
                    "label": "PostFiT_TOU",
                    "mode": "tou",
                    "import_tariff": 0.18,
                    "feed_in_tariff": 0.04,
                    "tou_periods": [
                        {"name": "Peak", "hours": [10, 11, 12, 13, 14, 15, 16, 17, 18, 19, 20, 21], "import_rate": 0.34, "export_rate": 0.04},
                        {"name": "Valley", "hours": [0, 1, 2, 3, 4, 5, 6, 7, 8, 9, 22, 23], "import_rate": 0.07, "export_rate": 0.03},
                    ],
                },
            ],
        }

    def _financial(self) -> dict:
        return {
            "currency": "USD",
            "project_life_years": 20,
            "discount_rate_pct": 7.0,
            "capex_per_kw_dc": 900.0,
            "battery_capex_per_kwh": 220.0,
            "opex_per_kw_year": 14.0,
            "vat": {"rate_pct": 13.0, "tariff_includes_vat": True, "deductible_capex_share": 0.85},
            "financing": {"equity_ratio_pct": 30.0, "loan_tenor_years": 10, "loan_interest_rate_pct": 4.5},
        }

    def test_calendar_bess_sizing_dual_accounting_and_bankable(self):
        result = optimize_bess_sizing(
            workspace=self.workspace, baseline_csv=self.pv, **self.inputs,
            bess_kwh_values=[0, 100, 200], pcs_kw_values=[50, 100], strategies=["tou_arbitrage"],
            tariff=None, dry_run=True, verbose=True,
        )
        self.assertTrue(result["calendar_mode"])
        self.assertEqual(result["evaluated_count"], 5)
        self.assertEqual(result["calendar_summary"]["phase_count"], 2)
        self.assertIsNotNone(result["best"])
        nonzero = [candidate for candidate in result["candidates"] if candidate["bess_kwh"] > 0]
        self.assertEqual(len(nonzero), 4)
        for candidate in nonzero:
            self.assertIn("pvsyst_native_pv_only", candidate["accounting_breakdown"])
            self.assertIn("extended_grid_charge_delta", candidate["accounting_breakdown"])
            self.assertIn("financing_summary", candidate)
            self.assertIn("tax_summary", candidate)
        for candidate in result["candidates"]:
            self.assertEqual(len(candidate["phase_breakdown"]), 2)

    def test_feasibility_study_calendar_with_bess_sizing_preflight_and_exec(self):
        store = SimpleNamespace(workspace=self.workspace, components=None)
        spec = dict(study_name="CalendarBessStudy", existing_csv=self.pv, bess_sizing=self.sizing, **self.inputs)
        result = run_feasibility_study(store, store, spec=spec, dry_run=True, verbose=True)
        self.assertTrue(result["bess_optimization"]["calendar_mode"])
        self.assertEqual(result["bess_optimization"]["evaluated_count"], 2)

        stage_two = dict(self.sizing, verify_top_k=1)
        with self.assertRaisesRegex(ValueError, "Stage 2|verify_top_k"):
            run_feasibility_study(store, store, spec=dict(spec, bess_sizing=stage_two), dry_run=True)
        with self.assertRaisesRegex(ValueError, "Stage 2|verify_top_k"):
            optimize_bess_sizing(workspace=self.workspace, baseline_csv=self.pv, tariff=None,
                                 **self.inputs, **stage_two, dry_run=True)


if __name__ == "__main__":
    unittest.main()
