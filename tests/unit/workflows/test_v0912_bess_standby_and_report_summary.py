"""Unit tests for v0.91.2 BLIND-027 (nighttime standby reconciliation) and BLIND-028 (report KPI summaries, xlsx resource, PR mean note)."""
from __future__ import annotations

import asyncio
import json
import os
import tempfile
import unittest
from contextlib import nullcontext
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from pvsyst_auto.api.context import create_mcp_server
from pvsyst_auto.engineering.economics import evaluate_economics
from pvsyst_auto.results import RegularResultCsv, summarize_native_results
from pvsyst_auto.workflows.bess_optimize import optimize_bess_sizing
from pvsyst_auto.workflows.report import generate_report


START = datetime(2024, 1, 1, 0, 0)


def _write_pv_csv(path: Path, *, scale: float = 1.0, night_kw: float = -0.02) -> None:
    lines = ["date;GlobInc;E_Grid;PR", ";W/m2;kW;ratio"]
    for h in range(8760):
        dt = START + timedelta(hours=h)
        day = 8 <= dt.hour < 16
        gi = 600.0 * scale if day else 0.0
        eg = 80.0 * scale if day else night_kw
        pr = 0.82 if day else 0.0
        lines.append(f"{dt.strftime('%d/%m/%y %H:%M')};{gi:.3f};{eg:.4f};{pr:.4f}")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


class V0912StandbyAndReportSummaryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        cls.ws = Path(tmp.name)
        for sub in ("Results", "UserHourly", "Projects"):
            (cls.ws / sub).mkdir(exist_ok=True)
        cls.csv_base = cls.ws / "Results" / "base_night_aux.csv"
        cls.csv_alt = cls.ws / "Results" / "alt_night_aux.csv"
        _write_pv_csv(cls.csv_base, scale=1.0, night_kw=-0.02)
        _write_pv_csv(cls.csv_alt, scale=1.05, night_kw=-0.02)

    def test_blind027_zero_bess_matches_evaluate_economics_with_night_standby(self) -> None:
        tariff = {
            "mode": "self_consumption_flat",
            "import_tariff": 0.18,
            "feed_in_tariff": 0.18,
            "self_consumption_ratio": 0.7,
        }
        financial = {
            "currency": "USD",
            "fixed_capex": 120000.0,
            "opex_per_kw_year": 15.0,
            "project_life_years": 25,
            "discount_rate_pct": 7.0,
            "first_year_degradation_pct": 1.0,
            "annual_degradation_pct": 0.5,
        }
        econ = evaluate_economics(
            workspace=self.ws,
            scenarios=[{"label": "PV_Base", "csv_name": self.csv_base.name, "installed_dc_kw": 100.0}],
            tariff=tariff,
            financial=financial,
            include_cashflow_schedule=False,
        )
        sc = econ["scenarios"][0]
        self.assertGreater(sc["night_auxiliary_import_kwh"], 100.0)
        econ_fin = sc["financials"]

        for streaming in (False, True):
            ctx = patch.object(RegularResultCsv, "load_columnar", return_value=None) if streaming else nullcontext()
            with self.subTest(streaming=streaming), ctx:
                opt = optimize_bess_sizing(
                    workspace=self.ws,
                    baseline_csv=self.csv_base.name,
                    installed_dc_kw=100.0,
                    bess_kwh_values=[0.0],
                    pcs_kw_values=[20.0],
                    strategies=["self_consumption"],
                    tariff=tariff,
                    financial=financial,
                    verbose=True,
                )
                pv0 = opt["best"]
                self.assertEqual(pv0["bess_kwh"], 0.0)
                self.assertAlmostEqual(pv0["year1_gross_benefit"], econ_fin["year1_gross_benefit"], delta=0.01)
                self.assertAlmostEqual(pv0["npv"], econ_fin["npv"], delta=0.05)

    def test_blind027_spot_zero_bess_reconciles_night_standby(self) -> None:
        tariff = {
            "mode": "spot",
            "spot_price": {
                "import_prices": [0.22] * 8760,
                "export_prices": [0.10] * 8760,
            },
        }
        financial = {
            "currency": "USD",
            "fixed_capex": 100000.0,
            "project_life_years": 1,
            "first_year_degradation_pct": 0.0,
            "annual_degradation_pct": 0.0,
            "discount_rate_pct": 0.0,
            "tariff_escalation_pct": 0.0,
        }
        econ = evaluate_economics(
            workspace=self.ws,
            scenarios=[{"label": "PV_Spot", "csv_name": self.csv_base.name, "installed_dc_kw": 100.0}],
            tariff=tariff,
            financial=financial,
            include_cashflow_schedule=False,
        )
        opt = optimize_bess_sizing(
            workspace=self.ws,
            baseline_csv=self.csv_base.name,
            installed_dc_kw=100.0,
            bess_kwh_values=[0.0],
            pcs_kw_values=[20.0],
            strategies=["spot_dp"],
            tariff=tariff,
            financial=financial,
            verbose=True,
        )
        self.assertAlmostEqual(
            opt["best"]["year1_gross_benefit"],
            econ["scenarios"][0]["financials"]["year1_gross_benefit"],
            delta=0.02,
        )

    def test_blind028_report_scenario_summaries_and_pr_mean_note_and_xlsx_resource(self) -> None:
        # 1) generate_report returns structured per-scenario KPIs and deltas
        rep = generate_report(
            workspace=self.ws,
            store=None,
            title="Comparison Report",
            output_name="cmp_v0912.html",
            excel_output_name="cmp_v0912.xlsx",
            scenarios=[
                {"label": "Base_20deg", "csv_name": self.csv_base.name, "installed_dc_kw": 100.0, "capex_total": 100000.0},
                {"label": "Edit_25deg", "csv_name": self.csv_alt.name, "installed_dc_kw": 100.0, "capex_total": 100000.0},
            ],
            tariff={"mode": "feed_in", "feed_in_tariff": 0.10, "import_tariff": 0.0},
            financial={"currency": "USD", "project_life_years": 25},
            language="en",
            plotlyjs="cdn",
            overwrite=True,
        )
        self.assertEqual(rep["status"], "generated")
        summaries = rep.get("scenario_summaries")
        self.assertIsInstance(summaries, list)
        self.assertEqual(len(summaries), 2)
        s0, s1 = summaries
        self.assertEqual(s0["label"], "Base_20deg")
        self.assertEqual(s1["label"], "Edit_25deg")
        self.assertGreater(s0["annual_e_grid_kwh"], 200000.0)
        self.assertAlmostEqual(s0["night_auxiliary_import_kwh"], 365 * 16 * 0.02, delta=0.01)
        self.assertAlmostEqual(s0["annual_e_grid_kwh"] - s0["net_grid_energy_kwh"],
                               s0["night_auxiliary_import_kwh"], delta=0.05)
        self.assertGreater(s0["annual_glob_inc_kwh_m2"], 1500.0)
        self.assertAlmostEqual(s0["pr_percent"], 82.0, delta=0.1)
        self.assertAlmostEqual(s0["delta_e_grid_kwh"], 0.0, delta=0.01)
        self.assertAlmostEqual(s1["delta_e_grid_pct"], 5.0, delta=0.01)
        self.assertIn("npv", s0)
        self.assertIn("year1_gross_benefit", s0)

        # 2) summarize_native_results adds clear PR mean_note without altering mean value
        res_sum = summarize_native_results(self.csv_base, ("E_Grid", "PR"))
        pr_info = res_sum["summary"]["PR"]
        self.assertAlmostEqual(pr_info["mean"], 0.82 * (8.0 / 24.0), delta=1e-4)
        self.assertIn("weighted_pr", pr_info.get("mean_note", ""))
        self.assertNotIn("mean_note", res_sum["summary"]["E_Grid"])

        # 3) pvsyst://workspace/results lists .xlsx files
        with patch.dict(os.environ, {"PVSYST_WORKSPACE": str(self.ws)}):
            mcp = create_mcp_server()
            block, = asyncio.run(mcp.read_resource("pvsyst://workspace/results"))
        files = json.loads(block.content)["files"]
        names = {item["name"] for item in files}
        self.assertIn("cmp_v0912.xlsx", names)
        self.assertIn("cmp_v0912.html", names)


if __name__ == "__main__":
    unittest.main()
